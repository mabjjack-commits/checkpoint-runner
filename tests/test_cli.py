"""Black-box tests. Each invocation uses an isolated Python and synthetic files."""

import hashlib
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-I", str(ROOT / "checkpoint_runner.py")]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(name="a", text="hello", **options):
    return dict(id=name, op="write", text=text, **options)


def source(name="a", file="sample", op="digest", **options):
    return dict(id=name, op=op, inputs=[file], **options)


class Runner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "job.json"
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.sample = self.inputs / "sample"
        self.work = self.root / ".checkpoint-job"
        self.log = self.work / "history.json"
        self.out = self.work / "a.out"

    def plan(self, *steps):
        self.path.write_text(json.dumps({"version": 1, "steps": steps}), encoding="utf-8")

    def cli(self, action="run", *args, code=0):
        result = subprocess.run(CLI + [action, "job.json", *args], cwd=self.root,
                                capture_output=True, text=True, timeout=12)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout if code in (0, 1) else result.stderr

    def status(self):
        return {s["step"]: s["state"] for s in json.loads(self.cli("status", "--json"))}

    def history(self):
        return json.loads(self.cli("history", "--json"))

    def spawn_until(self, marker=b"START a "):
        process = subprocess.Popen(CLI + ["run", "job.json"], cwd=self.root,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)

        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=4)

        self.addCleanup(cleanup)
        with selectors.DefaultSelector() as sel:
            sel.register(process.stdout, selectors.EVENT_READ)
            output = b""
            while marker not in output:
                self.assertTrue(sel.select(5), output)
                part = os.read(process.stdout.fileno(), 4096)
                self.assertTrue(part, output)
                output += part
        return process

    def test_no_write_and_graph_order(self):
        self.plan(source("last", "@b"), write("b", needs=["a"]), write())
        self.assertEqual(self.cli("validate"), "OK a -> b -> last\n")
        self.assertIn("RECHECK", self.cli("dry-run"))
        self.assertEqual(self.status(), {"a": "pending", "b": "blocked", "last": "blocked"})
        self.assertEqual(self.history(), [])
        self.assertFalse(self.work.exists())
        self.cli()
        self.assertEqual([r["step"] for r in self.history()], ["a", "b", "last"])

    def test_invalid_plans(self):
        cases = [
            [], [write(), write()], [write(needs=["b"]), source("b", "@a")],
            [source(file="@a")], [write(needs=["gone"])], [source(file="@gone")],
            [write(needs=["x", "x"])], [write("../x")], [write("A")],
            [write(command=["echo"])], [{"id": "x", "op": "shell"}],
            [write(timeout_ms=True)], [write(timeout_ms=0)], [write(retries=6)],
            [write(retry_ms=-1)], [write(stable_ms=60001)], [write(inputs=["a"])],
            [source(file="/tmp/sample")], [source(file="../example")],
            [source(file=".hidden")], [source(file="dir/file")],
            [source(op="verify", sha256="x")], [source(op="filter", contains="")],
            [dict(id="x", op="digest", inputs=["x"] * 17)],
            [write(f"step{i}") for i in range(65)], [write(text="x" * 65536)],
        ]
        for i, case in enumerate(cases):
            with self.subTest(case=i):
                self.plan(*case)
                self.cli(code=2)
                self.assertFalse(self.work.exists())

    def test_reject_bad_json(self):
        for invalid in (b"\xff", b"{", b'{"version":1,"version":1,"steps":[]}',
                        b'{"version":true,"steps":[]}', b"[NaN]", b"[2.4]",
                        b"[" * 4096 + b"]" * 4096, b"1" * 60000,
                        br'{"version":1,"steps":[{"id":"a","op":"write","text":"\ud800"}]}'):
            self.path.write_bytes(invalid)
            self.cli("validate", code=2)

    def test_manifest_and_unchanged_output(self):
        data = b"\xff\x00hello\n"
        self.sample.write_bytes(data)
        self.plan(source(), source("b", "sample", "verify", sha256=digest(data)))
        self.cli()
        self.assertEqual(json.loads(self.out.read_bytes()), [
            {"source": "sample", "content": {"bytes": len(data), "sha256": digest(data)}}])
        self.assertEqual(data, (self.work / "b.out").read_bytes())
        before = self.log.read_bytes()
        stamp = self.out.stat().st_mtime_ns
        self.sample.touch()
        self.assertEqual(self.cli().count("SKIP"), 2)
        self.assertEqual(before, self.log.read_bytes())
        self.assertEqual(stamp, self.out.stat().st_mtime_ns)
        self.assertEqual(self.history()[0]["output"]["sha256"], digest(self.out.read_bytes()))

    def test_done_path_uses_stdout_encoding_without_changing_results(self):
        text = "数据 €\n"
        for encoding in ("ascii", "cp1252", "utf-8"):
            with self.subTest(encoding=encoding):
                folder = Path("实验 €") / encoding
                (self.root / folder).mkdir(parents=True)
                job = folder / "job.json"
                self.plan(write(text=text), source("copy", "@a", "concat"))
                self.path.rename(self.root / job)
                # Ordinary startup is essential: -I ignores PYTHONIOENCODING.
                cmd = [sys.executable, str(ROOT / "checkpoint_runner.py")]
                env = {"LC_ALL": "C", "PYTHONUTF8": "1", "PYTHONIOENCODING": encoding,
                       "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}

                def invoke(action, *options):
                    proc = subprocess.run(cmd + [action, str(job), *options], cwd=self.root,
                                          env=env, capture_output=True, timeout=12)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(proc.stderr, b"")
                    return proc.stdout

                output = invoke("run")
                artifact = folder / ".checkpoint-job" / "copy.out"
                self.assertEqual(output.count(b"DONE "), 2)
                self.assertIn(str(artifact).encode(encoding, "backslashreplace"), output)
                self.assertEqual((self.root / artifact).read_bytes(), text.encode())
                rows = json.loads(invoke("status", "--json"))
                self.assertEqual([r["state"] for r in rows], ["success", "success"])
                self.assertEqual(rows[-1]["path"], str(artifact))
                history = self.root / artifact.parent / "history.json"
                before = history.read_bytes()
                self.assertEqual(invoke("run").count(b"SKIP "), 2)
                self.assertEqual(history.read_bytes(), before)

    def test_filter_summary_concat(self):
        self.sample.write_bytes(b"2\n-1\r\n 10\n\n")
        self.plan(source(op="filter", contains="1"), write("b", "3\n"),
                  {"id": "merge", "op": "concat", "inputs": ["@a", "@b"]},
                  source("stats", "@merge", "summary"))
        self.cli()
        self.assertEqual((self.work / "merge.out").read_bytes(), b"-1\r\n 10\n3\n")
        self.assertEqual(json.loads((self.work / "stats.out").read_bytes()),
                         dict(count=3, min=-1, max=10, sum=12, median_high=3, median_low=3))

    def test_changed_bytes_identical_stat_and_independent_branch(self):
        self.sample.write_bytes(b"xyz")
        self.plan(source(), source("b", "@a"), write("other"))
        self.cli()
        stamp = self.sample.stat()
        self.sample.write_bytes(b"123")
        os.utime(self.sample, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.status(), {"a": "stale", "b": "blocked", "other": "success"})
        self.assertIn("SKIP  other", self.cli())
        self.assertEqual([r["step"] for r in self.history()], ["a", "b", "other", "a", "b"])
        self.assertEqual(self.history()[-2]["evidence"]["inputs"][0]["content"]["sha256"],
                         digest(b"123"))
        self.sample.unlink()
        self.assertEqual(self.status()["a"], "input_missing")
        self.cli(code=1)
        self.assertEqual(self.status()["a"], "failed")

    def test_config_invalidates_dependencies_even_if_output_unchanged(self):
        self.plan(write(), write("b", needs=["a"]), source("c", "@b"))
        self.cli()
        self.plan(write(timeout_ms=1000), write("b", needs=["a"]), source("c", "@b"))
        self.assertEqual(self.cli().count("DONE"), 3)
        rows = self.history()
        for old, new in zip(rows[:3], rows[3:]):
            self.assertEqual(old["output"], new["output"])
            self.assertNotEqual(old["fingerprint"], new["fingerprint"])
        self.plan(write(timeout_ms=1000, retries=0), write("b", needs=["a"]), source("c", "@b"))
        self.assertEqual(self.cli().count("SKIP"), 3)

    def test_loss_and_modification_require_specific_confirmation(self):
        self.plan(write(), source("b", "@a"), write("other"))
        self.cli()
        self.out.unlink()
        (self.work / "other.out").write_bytes(b"manual")
        before = self.log.read_bytes()
        self.assertEqual(self.status(), {"a": "missing", "b": "blocked", "other": "modified"})
        self.cli(code=2)
        self.cli("resume", "--confirm", "x", code=2)
        self.cli("resume", "--confirm", "a", code=2)
        self.assertEqual(before, self.log.read_bytes())
        result = self.cli("resume", "--confirm", "a", "--confirm", "other")
        self.assertIn("SKIP  b", result)
        self.assertEqual(self.out.read_bytes(), b"hello")

    def test_bounded_failure_and_resume(self):
        self.plan(write("seed"), source(retries=2, retry_ms=0), source("b", "@a"))
        self.assertEqual(self.cli(code=1).count("FAIL"), 3)
        self.assertEqual(self.status(), {"seed": "success", "a": "failed", "b": "blocked"})
        self.assertEqual([r["try"] for r in self.history()], [1, 1, 2, 3])
        self.assertIsNone(self.history()[-1]["evidence"]["inputs"][0]["content"])
        self.sample.write_bytes(b"new")
        self.assertIn("resume", self.cli(code=2))
        self.assertIn("SKIP  seed", self.cli("resume"))
        self.assertEqual([r["state"] for r in self.history()][-2:], ["success", "success"])

    def test_success_on_next_retry_reads_new_input(self):
        self.plan(source(retries=2, retry_ms=500))
        process = self.spawn_until(b"FAIL  a ")
        self.sample.write_bytes(b"now ready")
        out, err = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, (out, err))
        rows = self.history()
        self.assertEqual([r["state"] for r in rows], ["failed", "success"])
        self.assertNotEqual(rows[0]["fingerprint"], rows[1]["fingerprint"])

    def test_timeout_is_recorded(self):
        self.sample.write_bytes(b"123")
        self.plan(source(stable_ms=500, timeout_ms=30, retries=1, retry_ms=0))
        self.assertEqual(self.cli(code=1).count("timeout"), 2)
        self.assertFalse(self.out.exists())
        self.assertEqual([r["error"] for r in self.history()], ["timeout", "timeout"])

    def test_input_changes_during_stability_check(self):
        self.sample.write_bytes(b"123")
        self.plan(source(stable_ms=500))
        process = self.spawn_until()
        self.sample.write_bytes(b"456")
        out, err = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 1, (out, err))
        self.assertIn("input changed", self.history()[-1]["error"])
        self.assertFalse(self.out.exists())

    def test_lock_kill_and_recovery(self):
        self.sample.write_bytes(b"ready")
        self.plan(write("seed"), source(stable_ms=10000), source("b", "@a"))
        process = self.spawn_until()
        before = self.log.read_bytes()
        for action in ("run", "status", "resume", "dry-run"):
            self.assertIn("busy", self.cli(action, code=3))
        self.assertEqual(before, self.log.read_bytes())
        process.kill()
        process.communicate(timeout=4)
        self.assertEqual(process.returncode, -signal.SIGKILL)
        self.assertEqual(self.status(), {"seed": "success", "a": "interrupted", "b": "blocked"})
        self.assertEqual(self.history()[-1]["state"], "interrupted")
        self.cli("resume", code=2)
        # Simulate a death after replacing the output but before committing success.
        self.out.write_bytes(b"uncertain")
        self.plan(write("seed"), source(), source("b", "@a"))
        self.assertIn("SKIP  seed", self.cli("resume", "--confirm", "a"))
        self.assertEqual([r["state"] for r in self.history()],
                         ["success", "interrupted", "success", "success"])
        self.assertNotEqual(self.out.read_bytes(), b"uncertain")

    def test_ctrl_c_and_sigterm(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                name = f"s{int(sig)}"
                self.plan(write(name, stable_ms=10000))
                process = self.spawn_until(f"START {name} ".encode())
                process.send_signal(sig)
                out, err = process.communicate(timeout=4)
                self.assertEqual(process.returncode, 130, (out, err))
                self.assertEqual(self.status()[name], "interrupted")
                self.assertIn(self.history()[-1]["state"], ("cancelled", "interrupted"))
                self.cli(code=2)
                self.plan(write(name))
                self.cli("resume", "--confirm", name)

    def test_bad_journal_never_reset(self):
        self.plan(write())
        self.cli()
        good = self.log.read_bytes()
        doc = json.loads(good)
        doc["attempts"][0]["output"] = {}
        doc["checksum"] = digest(json.dumps(doc["attempts"], sort_keys=True,
                                            separators=(",", ":")).encode())
        for bad in (good[:-5], good.replace(b"hello", b"hellO"), b"[]",
                    json.dumps(doc).encode(), b"\x00", b"x" * (8388608 + 1)):
            self.log.write_bytes(bad)
            self.assertIn("invalid journal", self.cli(code=2))
            self.assertEqual(self.log.read_bytes(), bad)
        self.log.unlink()
        self.assertIn("invalid journal", self.cli("resume", code=2))
        self.assertFalse(self.log.exists())

    def test_links_and_special_files(self):
        self.plan(source())
        target = self.root / "outside"
        target.write_bytes(b"safe")
        self.sample.symlink_to(target)
        self.cli(code=2)
        self.sample.unlink()
        os.link(target, self.sample)
        self.cli(code=2)
        self.sample.unlink()
        os.mkfifo(self.sample)
        self.cli(code=2)
        self.sample.unlink()
        self.inputs.rmdir()
        self.inputs.symlink_to(self.root)
        self.cli(code=2)
        self.plan(write())
        self.work.symlink_to(self.root)
        self.cli(code=2)
        self.work.unlink()
        self.cli()
        self.out.unlink()
        self.out.symlink_to(target)
        self.cli("resume", "--confirm", "a", code=2)
        self.assertEqual(target.read_bytes(), b"safe")

    def test_byte_budget_and_summary_limit(self):
        self.plan(source())
        self.sample.write_bytes(b"z" * (8388608 + 1))
        self.cli(code=2)
        self.sample.write_bytes(b"z" * 4194305)
        self.plan(dict(id="a", op="concat", inputs=["sample", "sample"]))
        self.cli(code=2)
        self.plan(source(op="summary"))
        self.sample.write_bytes(b"123\n" * 100001)
        self.cli(code=1)
        self.assertIn("100000", self.history()[-1]["error"])

    def test_wrong_checksum_and_unknown_output(self):
        self.sample.write_bytes(b"bad")
        self.plan(source(op="verify", sha256=digest(b"good")))
        self.assertIn("mismatch", self.cli(code=1))
        self.assertFalse(self.out.exists())
        self.plan(write("new"))
        path = self.work / "new.out"
        path.write_bytes(b"keep")
        self.assertIn("untracked", self.cli(code=2))
        self.assertEqual(path.read_bytes(), b"keep")

    def test_failed_attempt_preserves_user_edits(self):
        self.sample.write_bytes(b"valid")
        self.plan(source(op="verify", sha256=digest(b"valid")))
        self.cli()
        self.sample.write_bytes(b"bad")
        self.cli(code=1)
        self.out.write_bytes(b"my edit")
        self.sample.write_bytes(b"valid")
        self.assertEqual(self.status()["a"], "modified")
        self.cli("resume", code=2)
        self.assertEqual(self.out.read_bytes(), b"my edit")
        self.cli("resume", "--confirm", "a")
        self.assertEqual(self.out.read_bytes(), b"valid")

    def test_csv_verified_bytes_and_limits(self):
        self.sample.write_bytes(b'name,ms\r\n"a,b",27\r\nb,40\r\n')
        self.plan(source(op="verify", sha256=digest(self.sample.read_bytes())),
                  source("col", "@a", "column", column="ms"))
        self.cli()
        self.assertEqual((self.work / "col.out").read_bytes(), b"27\n40\n")
        self.plan(source(op="column", column="ms"))
        for data in (b"", b"ms,ms\n1,2\n", b"ms\n1,2\n", b"notms\n2\n",
                     b'ms\n"unclosed\n', b"ms\n\xff\n", b"ms\n" + b"x" * 65537):
            self.sample.write_bytes(data)
            self.assertIn("FAIL", self.cli("resume", code=1))

    def test_journal_limit_before_overwriting(self):
        self.plan(write())
        self.cli()
        doc = json.loads(self.log.read_bytes())
        doc["attempts"] = [dict(doc["attempts"][0], number=n) for n in range(1, 1001)]
        rows = json.dumps(doc["attempts"], sort_keys=True, separators=(",", ":")).encode()
        doc["checksum"] = digest(rows)
        self.log.write_text(json.dumps(doc), encoding="utf-8")
        before = self.log.read_bytes()
        self.plan(write(text="second"))
        self.assertIn("attempt limit", self.cli(code=2))
        self.assertEqual(self.log.read_bytes(), before)
        self.assertEqual(self.out.read_bytes(), b"hello")

    def test_example_reproducibility_and_recovery(self):
        for name, expected in [("batch", 81), ("trials", 136)]:
            self.path.write_bytes((ROOT / "examples" / f"{name}.json").read_bytes())
            for filename in ("times.txt", "events.txt", "trials.csv"):
                path = ROOT / "examples" / "inputs" / filename
                (self.inputs / filename).write_bytes(path.read_bytes())
            self.cli()
            stats = self.work / "stats.out"
            self.assertEqual(json.loads(stats.read_bytes())["sum"], expected)
            self.assertNotIn("START", self.cli())
            manifest = (self.work / "manifest.out").read_bytes()
            self.work.rename(self.root / f"archive-{name}")
            self.cli()
            self.assertEqual(manifest, (self.work / "manifest.out").read_bytes())
            self.work.rename(self.root / f"replay-{name}")
        self.path.write_bytes((ROOT / "examples" / "cycle.json").read_bytes())
        self.assertIn("cycle", self.cli("validate", code=2))
        self.path.write_bytes((ROOT / "examples" / "failure.json").read_bytes())
        self.assertEqual(self.cli(code=1).count("FAIL"), 3)
        (self.inputs / "arrival.txt").write_bytes(b"9\n10\n")
        self.assertIn("SKIP  seed", self.cli("resume"))
        self.assertEqual(json.loads((self.work / "stats.out").read_bytes())["sum"], 19)


if __name__ == "__main__":
    unittest.main()
