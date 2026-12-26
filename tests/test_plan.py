"""Black-box plan checks. No imports from the runner and no real user data."""
import hashlib
import json
import os
from pathlib import Path
import random
import selectors
import signal
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-I", str(ROOT / "checkpoint_runner.py")]


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def tree(root):
    """Track files and directories, including replacements and mtime-only writes."""
    result = {}
    for path in [root, *root.rglob("*")]:
        info = path.lstat()
        data = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        result[path.relative_to(root)] = (info.st_ino, info.st_mtime_ns, info.st_mode, data)
    return result


def write(name, text="sample", **options):
    return dict(id=name, op="write", text=text, **options)


def digest(name, *inputs, **options):
    return dict(id=name, op="digest", inputs=list(inputs), **options)


def indexed(report):
    return {r["step"]: r for r in report["steps"]}


def reasons(row):
    return {reason["code"]: reason for reason in row["reasons"]}


class PlanCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "job.json"
        self.work = self.root / ".checkpoint-job"
        self.history = self.work / "history.json"
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.sample = self.inputs / "raw"
        self.sample.write_bytes(b"123\n")

    def save(self, *steps):
        self.config.write_text(json.dumps({"version": 1, "steps": steps}), encoding="utf-8")

    def cli(self, action, *args, code=0):
        result = subprocess.run(CLI + [action, "job.json", *args], cwd=self.root, timeout=15,
                                text=True, capture_output=True)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout if code in (0, 1) else result.stderr

    def report(self):
        before = tree(self.root)
        result = json.loads(self.cli("plan", "--json"))
        self.assertEqual(tree(self.root), before)
        self.assertEqual(result["format"], 1)
        return result

    def compare(self, report, *args):
        """A definite action must agree with execution. A recheck may go either way."""
        text = self.cli(report["requirements"]["command"], *args)
        decisions = [(line.split()[1], line.split()[0]) for line in text.splitlines()
                     if line.startswith(("SKIP", "START"))]
        self.assertEqual([name for name, _ in decisions], list(indexed(report)))
        for row, (_, verb) in zip(report["steps"], decisions):
            if row["action"] != "recheck":
                self.assertEqual(row["action"], "reuse" if verb == "SKIP" else "run", row)
        return text

    def test_read_only_order_without_workspace_and_after_success(self):
        self.save(digest("z", "@a"), write("a"))
        first = self.report()
        self.assertEqual(list(indexed(first)), ["a", "z"])
        self.assertEqual(first["counts"], dict(reuse=0, run=2, recheck=0))
        self.assertIn("never_run", reasons(first["steps"][1]))
        self.assertFalse(self.work.exists())
        self.compare(first)
        ready = self.report()
        self.assertEqual(ready["counts"]["reuse"], 2)
        before = tree(self.root)
        self.assertIn("REUSE", self.cli("plan"))
        self.assertEqual(self.report(), ready)
        self.compare(ready)
        self.assertEqual(tree(self.root), before)
        self.assertNotIn(str(self.root), json.dumps(ready))

    def test_shared_dependency_root_leaf_and_same_stat_change(self):
        steps = [digest("root", "raw"), digest("left", "@root"),
                 write("right", needs=["root"]), digest("join", "@left", "@right"),
                 write("other")]
        self.save(*steps)
        self.cli("run")
        steps[3]["timeout_ms"] = 900
        self.save(*steps)
        report = self.report()
        self.assertEqual(report["counts"]["reuse"], 4)
        self.assertEqual(reasons(indexed(report)["join"])["config_changed"]["fields"],
                         ["timeout_ms"])
        self.compare(report)
        stat = self.sample.stat()
        self.sample.write_bytes(b"456\n")
        os.utime(self.sample, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        report = self.report()
        rows = indexed(report)
        self.assertEqual(rows["other"]["action"], "reuse")
        self.assertEqual(reasons(rows["root"])["input_changed"]["sources"], ["raw"])
        self.assertEqual(reasons(rows["join"])["upstream_changed"]["steps"], ["left", "right"])
        self.assertEqual(report["counts"], dict(run=4, reuse=1, recheck=0))
        self.compare(report)

    def test_missing_and_edited_artifacts_need_confirmation_not_blanket_invalidation(self):
        self.save(write("a"), write("b"), digest("merge", "@a", "@b"), digest("end", "@merge"))
        self.cli("run")
        (self.work / "a.out").unlink()
        (self.work / "b.out").write_bytes(b"patched")
        report = self.report()
        rows = indexed(report)
        self.assertEqual(report["requirements"]["confirm"], ["a", "b"])
        self.assertEqual(report["requirements"]["command"], "resume")
        self.assertIn("output_missing", reasons(rows["a"]))
        self.assertIn("output_modified", reasons(rows["b"]))
        self.assertEqual(rows["merge"]["action"], "recheck")
        self.assertEqual(rows["end"]["action"], "recheck")
        self.cli("resume", "--confirm", "a", code=2)
        self.assertIn("SKIP  end", self.compare(report, "--confirm", "a", "--confirm", "b"))

    def test_missing_input_then_failure_and_retry_budget(self):
        self.save(write("good"), digest("receive", "raw", retries=2, retry_ms=0),
                  digest("after", "@receive"))
        self.sample.unlink()
        self.assertIn("input_missing", reasons(indexed(self.report())["receive"]))
        self.assertEqual(self.cli("run", code=1).count("FAIL"), 3)
        self.sample.write_bytes(b"now ready")
        report = self.report()
        receiving = indexed(report)["receive"]
        self.assertEqual(receiving["last_try"], 3)
        self.assertEqual(reasons(receiving)["failed"]["cause"], "missing input")
        self.assertEqual(receiving["max_attempts"], 3)
        self.assertEqual(set(reasons(receiving)), {"failed", "input_restored"})
        self.assertEqual(report["requirements"]["command"], "resume")
        self.cli("run", code=2)
        self.compare(report)

    def test_transitive_reversion_after_stopping_before_consumer(self):
        self.save(write("a", "A"), digest("b", "@a"), digest("c", "@b"))
        self.cli("run")
        # Change an ancestor, then fail before b and c can observe the new revision.
        self.save(write("a", "B"), digest("barrier", "missing"), digest("b", "@a"),
                  digest("c", "@b"))
        self.cli("run", code=1)
        self.save(write("a", "A"), digest("b", "@a"), digest("c", "@b"))
        report = self.report()
        self.assertEqual(report["counts"], dict(run=1, reuse=0, recheck=2))
        self.assertEqual(self.compare(report).count("SKIP"), 2)

    def test_inconsistent_lineage_even_when_validly_encoded(self):
        self.save(write("a"), digest("b", "@a"))
        self.cli("run")
        doc = json.loads(self.history.read_bytes())
        child = doc["attempts"][1]
        child["evidence"]["upstream"]["a"][1] = "0" * 64
        child["fingerprint"] = fingerprint(child["evidence"])
        doc["checksum"] = fingerprint(doc["attempts"])
        self.history.write_text(json.dumps(doc))
        before = tree(self.root)
        for action in ("plan", "run", "status"):
            self.assertIn("invalid journal", self.cli(action, code=2))
        self.assertEqual(tree(self.root), before)
        self.history.write_bytes(b"truncated")
        self.assertIn("invalid journal", self.cli("plan", "--json", code=2))
        self.assertEqual(self.history.read_bytes(), b"truncated")

    def test_python_never_runs_or_auto_approves_and_redacts_arguments(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        marker = self.root / "marker"
        code = scripts / "check.py"
        code.write_text("from pathlib import Path\nimport sys\nPath(sys.argv[1]).touch()\n")
        job = dict(id="check", op="python", script="check.py", args=[str(marker), "private-arg"])
        self.save(job, digest("tail", "@check"))
        report = self.report()
        pin = hashlib.sha256(code.read_bytes()).hexdigest()
        self.assertEqual(report["requirements"]["python_review"],
                         [{"script": "check.py", "sha256": pin}])
        text = self.cli("plan")
        self.assertIn("REVIEW", text)
        self.assertNotIn("private-arg", text + json.dumps(report))
        self.assertNotIn(str(self.root), text + json.dumps(report))
        self.cli("plan", "--allow-python", "check.py=" + pin, code=2)
        self.cli("run", code=2)
        self.assertFalse(marker.exists())
        self.compare(report, "--allow-python", "check.py=" + pin)
        marker.unlink()
        job["args"][1] = "new-private-arg"
        self.save(job, digest("tail", "@check"))
        code.write_text(code.read_text() + "# reviewed change\n")
        changed = self.report()
        self.assertFalse(marker.exists())
        self.assertEqual(changed["counts"]["run"], 2)
        direct = reasons(indexed(changed)["check"])
        self.assertEqual(direct["config_changed"]["fields"], ["args"])
        self.assertIn("script_changed", direct)
        self.cli("run", "--allow-python", "check.py=" + pin, code=2)
        self.assertFalse(marker.exists())

    def test_lock_and_abandoned_attempt(self):
        self.save(write("a", stable_ms=12000))
        proc = subprocess.Popen(CLI + ["run", "job.json"], cwd=self.root,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with selectors.DefaultSelector() as events:
                events.register(proc.stdout, selectors.EVENT_READ)
                self.assertTrue(events.select(5))
                self.assertIn(b"START a", proc.stdout.readline())
            self.assertIn("busy", self.cli("plan", code=3))
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        before = self.history.read_bytes()
        report = self.report()
        self.assertEqual(self.history.read_bytes(), before)
        self.assertEqual(indexed(report)["a"]["last_state"], "interrupted")
        self.assertEqual(report["requirements"]["confirm"], ["a"])
        self.save(write("a"))
        self.compare(self.report(), "--confirm", "a")

    def test_bad_plan_and_links_fail_closed(self):
        self.save(digest("a", "@b"), digest("b", "@a"))
        self.assertIn("cycle", self.cli("plan", code=2))
        self.save(write("a"), digest("b", "@a", "linked"))
        (self.inputs / "linked").symlink_to(self.sample)
        self.cli("plan", "--json", code=2)
        self.assertFalse(self.work.exists())

    def test_independent_graph_oracle_seed_7403(self):
        # An independent forward reachability oracle. No use of execution fingerprints.
        rng = random.Random(7403)
        names = [f"n{i}" for i in range(14)]
        parents, steps = {}, []
        for i, name in enumerate(names):
            deps = rng.sample(names[:i], min(i, rng.randint(0, 3)))
            parents[name] = deps
            filename = name + ".txt"
            (self.inputs / filename).write_bytes(b"0")
            steps.append(digest(name, filename, *["@" + d for d in deps[::2]], needs=deps[1::2]))
        rng.shuffle(steps)
        self.save(*steps)
        self.cli("run")
        for turn in range(1, 11):
            changed = set(rng.sample(names, rng.randint(1, 3)))
            for name in changed:
                (self.inputs / (name + ".txt")).write_text(str(turn))
            expected = set(changed)
            for name in names:
                if expected.intersection(parents[name]):
                    expected.add(name)
            report = self.report()
            actual = {s["step"] for s in report["steps"] if s["action"] == "run"}
            self.assertEqual(actual, expected)
            self.assertEqual(report["counts"]["recheck"], 0)
            self.compare(report)


if __name__ == "__main__":
    unittest.main()
