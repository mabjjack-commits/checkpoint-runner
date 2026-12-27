"""Only self-authored programs and synthetic files in private temporary directories."""
import fcntl
import hashlib
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-I", str(ROOT / "checkpoint_runner.py")]
FAKE_ENV = {"LC_ALL": "C", "DEMO_TOKEN": "synthetic", "PYTHONPATH": "unused",
            "HOME": "fake", "PATH": "not-inherited"}
COPY = "import sys\nsys.stdout.buffer.write(sys.stdin.buffer.read())\n"
# Synthetic child holds a lock for up to ten seconds, so the test can check
# liveness without inspecting process lists or relying on platform zombie states.
HOLDER = """import fcntl, sys, time
from pathlib import Path
path = Path(sys.argv[1])
with path.open("wb") as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    stream.write(b"ready")
    stream.flush()
    time.sleep(10)
"""
PARENT = """import subprocess, sys, time
from pathlib import Path
worker = subprocess.Popen([sys.executable, "-I", "-S", "-c", %r, sys.argv[1]])
marker = Path(sys.argv[1])
while not marker.exists() or marker.stat().st_size == 0:
    time.sleep(0.01)
if sys.argv[2] == "sleep":
    time.sleep(10)
print("done")
""" % HOLDER


def sha(data):
    return hashlib.sha256(data).hexdigest()


class PythonPlan(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "job.json"
        self.work = self.root / ".checkpoint-job"
        self.out = self.work / "transform.out"
        self.marker = self.root / "marker"
        self.script = self.root / "scripts" / "test.py"
        self.script.parent.mkdir()
        self.script.write_text(COPY)
        self.sample = self.root / "inputs" / "numbers"
        self.sample.parent.mkdir()
        self.sample.write_bytes(b"1\n2\n")
        self.plan()

    def plan(self, **options):
        step = dict(id="transform", op="python", script="test.py", inputs=["numbers"])
        step.update(options)
        self.path.write_text(json.dumps({"version": 1, "steps": [
            {"id": "seed", "op": "write", "text": "constant"}, step,
            {"id": "report", "op": "digest", "inputs": ["@transform"]}]}))

    def grant(self):
        return ["--allow-python", f"test.py={sha(self.script.read_bytes())}"]

    def command(self, action, args):
        return CLI + [action, "job.json", *args]

    def invoke(self, action="run", *args, code=0):
        cmd = self.command(action, args)
        result = subprocess.run(cmd, cwd=self.root, env=FAKE_ENV,
                                timeout=15, text=True, capture_output=True)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def history(self):
        return json.loads(self.invoke("history", "--json"))

    def run_allowed(self, code=0):
        return self.invoke("run", *self.grant(), code=code)

    def wait_for_worker(self):
        proc = subprocess.Popen(self.command("run", self.grant()), cwd=self.root,
                                env=FAKE_ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)

        self.addCleanup(cleanup)
        deadline = time.monotonic() + 5
        while not self.marker.exists() or not self.marker.stat().st_size:
            if time.monotonic() >= deadline or proc.poll() is not None:
                self.fail("synthetic worker never acquired its marker lock")
            time.sleep(0.02)
        return proc

    def check_released(self):
        end = time.monotonic() + 4
        with self.marker.open("rb") as marker:
            while True:
                try:
                    fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self.assertLess(time.monotonic(), end, "descendant retained its lock")
                    time.sleep(0.02)
        while list(self.work.glob(".stage-*")) and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(list(self.work.glob(".stage-*")), [])

    def test_default_refusal_and_read_only_preview(self):
        self.script.write_text("from pathlib import Path\nimport sys\nPath(sys.argv[1]).touch()\n")
        self.plan(args=[str(self.marker)])
        self.invoke("validate")
        self.assertIn(sha(self.script.read_bytes()), self.invoke("dry-run"))
        self.invoke("status", "--json")
        for args in ([], ["--allow-python", "test.py"], ["--allow-python", "test.py=" + "0"*64],
                     self.grant() * 2, ["--allow-python", "other.py=" + sha(self.script.read_bytes())]):
            self.assertIn("approval mismatch", self.invoke("run", *args, code=2))
        self.invoke("resume", code=2)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.work.exists())

    def test_unsafe_names_fields_and_resource_limits(self):
        for opts in ({"script": "/x.py"}, {"script": "../x.py"}, {"script": "-c"},
                     {"script": "x.txt"}, {"script": "nested/x.py"}, {"script": "hi.PY"},
                     {"args": "command"}, {"args": [1]}, {"args": ["a\0b"]},
                     {"args": ["a"] * 33}, {"args": ["x" * 1025]}, {"env": {}},
                     {"allow_python": True}, {"shell": True}, {"cwd": "."}):
            with self.subTest(opts=opts):
                self.plan(**opts)
                self.invoke("validate", code=2)
        self.plan()
        self.script.write_bytes(b" " * (256 * 1024 + 1))
        self.invoke("dry-run", code=2)
        self.script.unlink()
        self.script.symlink_to(self.sample)
        self.invoke("run", code=2)
        self.script.unlink()
        self.script.parent.rmdir()
        self.script.parent.symlink_to(self.sample.parent)
        self.invoke("run", code=2)
        self.assertFalse(self.work.exists())

    def test_literal_arguments_minimal_environment_and_staged_bytes(self):
        self.script.write_text("""import json, os, sys
from pathlib import Path
assert sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
assert os.environ.get("LC_ALL") == "C"
assert not any(key in os.environ for key in ("HOME", "PATH", "DEMO_TOKEN", "PYTHONPATH"))
assert sys.stdin.buffer.read() == Path("input-0").read_bytes() == b"1\\n2\\n"
assert Path("input-1").read_bytes() == b"constant"
Path("input-0").write_bytes(b"scratch")
print(json.dumps(sys.argv[1:]))
""")
        args = ["hello world", "参数", "$HOME", "$(unused)", ";", "--help", "", "*"]
        self.plan(args=args, inputs=["numbers", "@seed"])
        self.run_allowed()
        self.assertEqual(json.loads(self.out.read_bytes()), args)
        self.assertEqual(self.sample.read_bytes(), b"1\n2\n")
        self.assertEqual((self.work / "seed.out").read_bytes(), b"constant")
        self.assertFalse(list(self.work.glob(".stage-*")))
        row = self.history()[1]["evidence"]
        self.assertEqual(row["config"]["args"], args)
        self.assertEqual(row["python"]["source"]["sha256"], sha(self.script.read_bytes()))
        self.assertEqual(row["python"]["runner"],
                         subprocess.check_output(CLI + ["--version"], text=True).strip())
        self.assertIn(sys.implementation.name, row["python"]["runtime"])
        self.assertNotIn("DEMO_TOKEN", (self.work / "history.json").read_text())

    def test_script_pins_config_input_and_dependency_invalidation(self):
        old = self.grant()
        self.run_allowed()
        self.assertEqual(self.run_allowed().count("SKIP"), 3)
        self.invoke("run", code=2)
        self.script.write_text(COPY + "# change bytes, same output\n")
        self.assertEqual(json.loads(self.invoke("status", "--json"))[1]["state"], "stale")
        self.invoke("run", *old, code=2)
        self.assertEqual(len(self.history()), 3)
        self.assertEqual(self.run_allowed().count("DONE"), 2)
        self.plan(args=["different"])
        self.assertEqual(self.run_allowed().count("DONE"), 2)
        self.sample.write_bytes(b"3\n4\n")
        self.assertEqual(self.run_allowed().count("DONE"), 2)
        rows = [r for r in self.history() if r["step"] == "transform"]
        self.assertEqual(len(set(r["fingerprint"] for r in rows)), 4)
        self.assertEqual(self.out.read_bytes(), b"3\n4\n")

    def test_multiple_programs_all_pinned_before_first_write(self):
        other = self.script.with_name("second.py")
        other.write_text(COPY)
        doc = json.loads(self.path.read_text())
        doc["steps"].append(dict(id="other", op="python", script="second.py",
                                 inputs=["@transform"]))
        self.path.write_text(json.dumps(doc))
        self.invoke("run", *self.grant(), code=2)
        self.assertFalse(self.work.exists())
        self.invoke("run", *self.grant(), "--allow-python", "second.py=" + sha(other.read_bytes()))
        self.assertEqual((self.work / "other.out").read_bytes(), self.sample.read_bytes())

    def test_exit_failure_retry_stderr_and_resume(self):
        self.script.write_text("""import sys
print("partial output")
print("diagnostic-do-not-store", file=sys.stderr)
sys.exit(17)
""")
        self.plan(retries=1, retry_ms=5)
        result = self.run_allowed(code=1)
        self.assertEqual(result.count("exit 17"), 2)
        self.assertNotIn("diagnostic-do-not-store", result)
        self.assertNotIn("diagnostic-do-not-store", (self.work / "history.json").read_text())
        self.assertFalse(self.out.exists())
        self.script.write_text(COPY)
        self.invoke("resume", code=2)
        self.assertIn("SKIP  seed", self.invoke("resume", *self.grant()))
        self.assertEqual([r["state"] for r in self.history()],
                         ["success", "failed", "failed", "success", "success"])

    def test_inherited_ignored_sigchld_does_not_hide_worker_failure(self):
        self.run_allowed()
        previous = self.out.read_bytes()
        self.script.write_text("print('partial', flush=True)\nraise SystemExit(17)\n")
        # A launcher can arrange automatic child reaping across exec. Change
        # the disposition only in the launcher, never in the test process.
        launcher = ("import os, signal, sys\n"
                    "signal.signal(signal.SIGCHLD, signal.SIG_IGN)\n"
                    "os.execv(sys.executable, sys.argv[1:])\n")
        proc = subprocess.run(
            [sys.executable, "-I", "-c", launcher, *self.command("run", self.grant())],
            cwd=self.root, env=FAKE_ENV, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("python worker exit 17", proc.stdout)
        self.assertEqual(self.out.read_bytes(), previous)
        self.assertEqual([(r["step"], r["state"]) for r in self.history()],
                         [("seed", "success"), ("transform", "success"),
                          ("report", "success"), ("transform", "failed")])
        self.run_allowed(code=2)

    def test_stdout_overflow_does_not_replace_previous_output(self):
        self.run_allowed()
        self.script.write_text("""import sys
sys.stdout.buffer.write(b"x" * (8388608 + 1))
""")
        self.assertIn("stdout exceeds", self.run_allowed(code=1))
        self.assertEqual(self.out.read_bytes(), self.sample.read_bytes())
        self.assertFalse(list(self.work.glob(".stage-*")))
        self.script.write_text("import sys\nsys.stdout.buffer.write(b'x' * 8388608)\n")
        self.invoke("resume", *self.grant())
        self.assertEqual(self.out.stat().st_size, 8388608)

    def test_timeout_terminates_real_group(self):
        self.script.write_text(PARENT)
        self.plan(args=[str(self.marker), "sleep"], timeout_ms=1500)
        self.assertIn("timeout", self.run_allowed(code=1))
        self.check_released()
        self.assertFalse(self.out.exists())
        self.assertEqual(self.history()[-1]["state"], "failed")

    def test_exiting_script_cannot_leave_ordinary_descendant(self):
        self.script.write_text(PARENT)
        self.plan(args=[str(self.marker), "exit"], timeout_ms=4000)
        self.run_allowed()
        self.check_released()
        self.assertEqual(self.out.read_bytes(), b"done\n")

    def interrupt(self, sig):
        self.script.write_text(PARENT)
        self.plan(args=[str(self.marker), "sleep"])
        process = self.wait_for_worker()
        self.invoke("status", code=3)
        process.send_signal(sig)
        out, err = process.communicate(timeout=6)
        self.assertEqual(process.returncode, -9 if sig == signal.SIGKILL else 130, (out, err))
        self.check_released()
        self.assertFalse(self.out.exists())
        limit = time.monotonic() + 3
        while True:
            result = subprocess.run(self.command("status", []), cwd=self.root, env=FAKE_ENV,
                                    capture_output=True, timeout=5)
            if result.returncode != 3 or time.monotonic() > limit:
                break
            time.sleep(0.05)
        self.assertIn(b"interrupted", result.stdout)
        self.script.write_text(COPY)
        self.invoke("resume", *self.grant(), code=2)
        self.invoke("resume", "--confirm", "transform", code=2)
        self.invoke("resume", "--confirm", "transform", *self.grant())
        self.assertEqual(self.out.read_bytes(), self.sample.read_bytes())

    def test_sigint_and_confirmed_resume(self):
        self.interrupt(signal.SIGINT)

    def test_sigterm_and_confirmed_resume(self):
        self.interrupt(signal.SIGTERM)

    def test_sigkill_monitor_and_confirmed_resume(self):
        self.interrupt(signal.SIGKILL)

    def test_change_after_preflight_never_runs_replacement(self):
        doc = json.loads(self.path.read_text())
        doc["steps"][0]["stable_ms"] = 750
        self.path.write_text(json.dumps(doc))
        process = subprocess.Popen(self.command("run", self.grant()), cwd=self.root, env=FAKE_ENV,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            self.assertIn(b"START seed", process.stdout.readline())
            self.script.write_text("print('replaced')\n")
            out, err = process.communicate(timeout=6)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
        self.assertEqual(process.returncode, 2, (out, err))
        self.assertIn(b"script changed", err)
        self.assertFalse(self.out.exists())
        self.assertEqual(len(self.history()), 1)

    def test_corrupt_python_metadata_with_recomputed_checksum(self):
        self.run_allowed()
        journal = self.work / "history.json"
        doc = json.loads(journal.read_bytes())

        def encoded(value):
            return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

        row = doc["attempts"][1]
        row["evidence"]["python"]["source"]["bytes"] = 262145
        row["fingerprint"] = sha(encoded(row["evidence"]))
        doc["checksum"] = sha(encoded(doc["attempts"]))
        journal.write_bytes(encoded(doc))
        self.assertIn("invalid journal", self.run_allowed(code=2))
        self.assertEqual(journal.read_bytes(), encoded(doc))

    def test_no_inputs_eof_and_exit_zero_empty_output(self):
        self.script.write_text("import sys\nassert sys.stdin.buffer.read() == b''\n")
        self.plan(inputs=[])
        self.run_allowed()
        self.assertEqual(self.out.read_bytes(), b"")
        self.assertEqual(self.run_allowed().count("SKIP"), 3)

    def test_reviewed_example_is_replayable(self):
        demo = ROOT / "examples"
        self.path.write_bytes((demo / "python.json").read_bytes())
        (self.sample.parent / "times.txt").write_bytes((demo / "inputs" / "times.txt").read_bytes())
        (self.script.parent / "scale.py").write_bytes((demo / "scripts" / "scale.py").read_bytes())
        grant = ["--allow-python",
                 "scale.py=8d89a78e42f73ffb84fdd082c22c6c95d56fd614c515ee0835a503754229c68f"]
        self.invoke("run", code=2)
        self.invoke("run", *grant)
        self.assertEqual((self.work / "scaled.out").read_bytes(), b"210\n50\n340\n")
        self.assertEqual(json.loads((self.work / "stats.out").read_bytes())["sum"], 600)
        self.assertEqual(self.invoke("run", *grant).count("SKIP"), 3)


if __name__ == "__main__":
    unittest.main()
