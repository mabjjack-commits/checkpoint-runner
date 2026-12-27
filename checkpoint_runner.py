#!/usr/bin/env python3
"""Checkpoint Runner. Serial, content-aware local file jobs on macOS and Linux."""

import argparse
import contextlib
import csv
import datetime
import fcntl
import functools
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time


VERSION = "1.2.1"
SCRIPT_LIMIT = 256 * 1024
SCRIPT_NAME = r"[a-z][a-z0-9_-]{0,63}\.py"
ENGINE = 2  # Bump when the meaning or bytes of an operation change.
CONFIG_LIMIT = 64 * 1024
DATA_LIMIT = 8 * 1024 * 1024
LOG_LIMIT = 8 * 1024 * 1024
MAX_ATTEMPTS = 1000
ID = r"[a-z][a-z0-9_-]{0,39}"
FILE = r"[a-z0-9][a-z0-9._-]{0,99}"
HASH = r"[0-9a-f]{64}"
OPTIONS = {
    "timeout_ms": (30000, 1, 300000),
    "stable_ms": (0, 0, 60000),
    "retries": (0, 0, 5),
    "retry_ms": (250, 0, 60000),
}
OPERATIONS = {
    "write": ("text", 0, 0),
    "python": ("script", 0, 16),
    "concat": (None, 1, 16),
    "digest": (None, 1, 16),
    "verify": ("sha256", 1, 1),
    "filter": ("contains", 1, 1),
    "summary": (None, 1, 1),
    "column": ("column", 1, 1),
}


class Problem(Exception):
    """Bad plan, unsafe path or invalid state. Never retry automatically."""


class Busy(Problem):
    pass


class Failure(Exception):
    """An operation failed. May retry under the plan's bounded policy."""


class Cancel(KeyboardInterrupt):
    pass


def require(ok, message):
    if not ok:
        raise Problem(message)


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("ascii")


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def decode(data):
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                          parse_constant=reject_number, parse_float=reject_number,
                          parse_int=bounded_int)
    except (ValueError, RecursionError) as exc:
        raise Problem("invalid or overly nested UTF-8 JSON") from exc


def reject_number(_):
    raise Problem("only integer JSON numbers are supported")


def bounded_int(value):
    require(len(value) <= 16, "integer too long")
    return int(value)


def directory(path):
    require(stat.S_ISDIR(path.lstat().st_mode), f"expected real directory: {path.name}")


def read(path, limit):
    # Check the type before opening so named pipes and device files are never read.
    def check(info):
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                f"expected single-link regular file: {path.name}")
        require(info.st_size <= limit, f"byte limit exceeded: {path.name}")

    check(path.lstat())
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        check(os.fstat(fd))
        data = stream.read(limit + 1)
    require(len(data) <= limit, f"byte limit exceeded: {path.name}")
    return data


def normalize(raw):
    require(isinstance(raw, dict), "each step must be an object")
    name, op = raw.get("id"), raw.get("op")
    require(matches(ID, name), "invalid step id")
    require(isinstance(op, str) and op in OPERATIONS, f"{name}: unknown operation")
    field, low, high = OPERATIONS[op]
    allowed = {"id", "op", "inputs", "needs", *OPTIONS}
    if field:
        allowed.add(field)
        value = raw.get(field)
        require(isinstance(value, str), f"{name}: expected string {field}")
        value.encode("utf-8")
        if op == "python":
            require(matches(SCRIPT_NAME, value), f"{name}: invalid local script name")
            allowed.add("args")
        if op == "column":
            require(1 <= len(value.encode()) <= 256, f"{name}: invalid column length")
        if op == "verify":
            require(matches(HASH, value), f"{name}: expected lower-case SHA-256")
        if op == "filter":
            require(1 <= len(value.encode()) <= 256, f"{name}: invalid contains length")
    require(raw.keys() <= allowed, f"{name}: unknown step field")
    step = dict(raw)
    if op == "python":
        args = step.setdefault("args", [])
        require(isinstance(args, list) and len(args) <= 32 and all(
            isinstance(a, str) and "\x00" not in a and len(a.encode()) <= 1024 for a in args
        ), f"{name}: expected at most 32 literal strings up to 1024 bytes each")
    sources = step.setdefault("inputs", [])
    require(isinstance(sources, list) and low <= len(sources) <= high,
            f"{name}: expected {low}..{high} inputs")
    for source in sources:
        require(matches(FILE, source) or matches("@" + ID, source),
                f"{name}: invalid input name")
    needs = step.setdefault("needs", [])
    require(isinstance(needs, list) and len(needs) <= 64
            and all(matches(ID, dep) for dep in needs)
            and len(needs) == len(set(needs)), f"{name}: invalid needs")
    for key, (default, minimum, maximum) in OPTIONS.items():
        number = step.setdefault(key, default)
        require(type(number) is int and minimum <= number <= maximum,
                f"{name}: {key} must be {minimum}..{maximum}")
    return step


def dependencies(step):
    refs = [s[1:] for s in step["inputs"] if s.startswith("@")]
    return list(dict.fromkeys(step["needs"] + refs))


def plan(path):
    doc = decode(read(path, CONFIG_LIMIT))
    require(isinstance(doc, dict) and doc.keys() == {"version", "steps"}
            and type(doc["version"]) is int and doc["version"] == 1,
            "expected version 1 and steps")
    rows = doc["steps"]
    require(isinstance(rows, list) and 1 <= len(rows) <= 64, "expected 1..64 steps")
    steps = {}
    for row in rows:
        step = normalize(row)
        require(step["id"] not in steps, f"duplicate step {step['id']}")
        steps[step["id"]] = step

    ordered = {}
    stack = []

    def visit(name):
        require(name in steps, f"unknown dependency {name}")
        if name in ordered:
            return
        if name in stack:
            raise Problem("cycle: " + " -> ".join(stack + [name]))
        stack.append(name)
        for dep in dependencies(steps[name]):
            visit(dep)
        stack.pop()
        ordered[name] = steps[name]

    for name in steps:
        visit(name)
    return ordered


def metadata(data):
    return {"bytes": len(data), "sha256": sha(data)}


def read_external(root, source, remaining):
    try:
        directory(root / "inputs")
        return read(root / "inputs" / source, remaining)
    except FileNotFoundError:
        return None


def snapshot(root, work, step, ready, programs):
    """Hash the same immutable byte strings that the operation will receive."""
    parts, info = [], []
    remaining = DATA_LIMIT
    for source in step["inputs"]:
        if source.startswith("@"):
            path = work / (source[1:] + ".out")
            try:
                data = read(path, remaining)
            except FileNotFoundError as exc:
                raise Problem(f"dependency disappeared: {source}") from exc
            require(metadata(data) == ready[source[1:]]["output"],
                    f"dependency changed: {source}")
        else:
            data = read_external(root, source, remaining)
        info.append({"source": source, "content": metadata(data) if data is not None else None})
        if data is not None:
            remaining -= len(data)
            parts.append(data)
    upstream = {k: [ready[k]["fingerprint"], ready[k]["output"]["sha256"]]
                for k in dependencies(step)}
    evidence = {"engine": ENGINE, "config": step, "inputs": info, "upstream": upstream}
    if step["op"] == "python":
        evidence["python"] = python_evidence(programs[step["script"]])
    return parts, evidence


def summary(data):
    values = []
    for line in lines(data):
        token = line.strip()
        if not token:
            continue
        if len(values) >= 100000 or not re.fullmatch(rb"[+-]?[0-9]{1,18}", token):
            raise Failure("summary needs at most 100000 integers of 1..18 digits")
        values.append(int(token))
    if not values:
        raise Failure("summary has no integers")
    values.sort()
    n = len(values)
    return {"count": n, "sum": sum(values), "min": values[0], "max": values[-1],
            "median_low": values[(n - 1) // 2], "median_high": values[n // 2]}


def lines(data):
    # Avoid allocating a list of millions of strings for a newline-only file.
    return io.BytesIO(data)


def column(data, name):
    """One CSV record per physical line, with a bounded parser working set."""
    result = io.BytesIO()
    width, index = None, None
    for number, raw in enumerate(lines(data), 1):
        if len(raw) > 65536 or number > 100001:
            raise Failure("CSV exceeds 64 KiB per line or 100000 data rows")
        try:
            row = next(csv.reader([raw.decode("utf-8")], strict=True))
        except (csv.Error, UnicodeDecodeError, StopIteration) as exc:
            raise Failure(f"invalid UTF-8 CSV at line {number}") from exc
        if number == 1:
            if len(row) != len(set(row)) or name not in row:
                raise Failure("missing column or duplicate CSV headers")
            index, width = row.index(name), len(row)
        elif len(row) != width:
            raise Failure(f"wrong CSV field count at line {number}")
        else:
            result.write(row[index].encode("utf-8") + b"\n")
    if width is None:
        raise Failure("missing CSV header")
    return result.getvalue()


def operate(step, parts, info):
    op = step["op"]
    if op == "write":
        return step["text"].encode("utf-8")
    if op == "concat":
        return b"".join(parts)
    if op == "filter":
        needle = step["contains"].encode("utf-8")
        result = io.BytesIO()
        for line in lines(parts[0]):
            if needle in line:
                result.write(line)
        return result.getvalue()
    if op == "column":
        return column(parts[0], step["column"])
    if op == "summary":
        return encode(summary(parts[0])) + b"\n"
    if op == "verify":
        if info[0]["content"]["sha256"] != step["sha256"]:
            raise Failure("SHA-256 mismatch")
        return parts[0]
    require(op == "digest", "unsupported operation")
    return encode(info) + b"\n"


def script_snapshot(root, name):
    directory(root / "scripts")
    return read(root / "scripts" / name, SCRIPT_LIMIT)


def load_scripts(steps, root, grants):
    """Read explicitly named programs only. Never obtain permission from a plan."""
    names = {s["script"] for s in steps.values() if s["op"] == "python"}
    programs = {name: script_snapshot(root, name) for name in sorted(names)}
    if grants is not None:
        expected = {f"{name}={sha(data)}" for name, data in programs.items()}
        require(len(grants) == len(expected) and set(grants) == expected,
                "script approval mismatch. Review the plan and scripts before using "
                "--allow-python NAME.py=SHA256 for each program (see dry-run)")
    return programs


def python_evidence(program):
    return {"source": metadata(program), "runner": VERSION, "protocol": 1,
            "runtime": sys.implementation.name + "-" + sys.version.split()[0]}


# Constant monitor code. No text from the plan is interpolated here.
# The monitor holds a copy of the directory lock until it reaps the child.
# Its stdin is a liveness pipe: even a SIGKILL of the runner closes that pipe.
MONITOR = r"""
import os, select, shutil, signal, subprocess, sys, time

signal.pthread_sigmask(signal.SIG_SETMASK, [])
finished = False

def exited(*unused):
    global finished
    finished = True

signal.signal(signal.SIGCHLD, exited)
stage = os.getcwd()
end = time.monotonic() + int(sys.argv[1]) / 1000 + 2
command = [sys.executable, "-I", "-S", "-B", "-X", "utf8", *sys.argv[2:]]
if select.select([0], [], [], 0)[0]:
    shutil.rmtree(stage, ignore_errors=True)
    sys.exit(125)
with open("input-0" if os.path.exists("input-0") else os.devnull, "rb") as first:
    child = subprocess.Popen(command, stdin=first, start_new_session=True,
                             env={"LC_ALL": "C"}, shell=False, close_fds=True)
lost = False
try:
    while not finished:
        if select.select([0], [], [], 0.05)[0] or time.monotonic() >= end:
            lost = True
            break
finally:
    # Do not poll/reap before signalling. Retain the group leader's PID until
    # cleanup, including when it exited with descendants still using stdout.
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Darwin can report EPERM for a group with only the exited leader.
        if not finished:
            raise
    result = child.wait()
    if lost:
        shutil.rmtree(stage, ignore_errors=True)
sys.exit(125 if lost else result if result >= 0 else 128 - result)
"""


@contextlib.contextmanager
def defer_signals():
    watched = {signal.SIGINT, signal.SIGTERM, signal.SIGALRM}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, watched)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def run_script(step, program, parts, work, lock_fd):
    with tempfile.TemporaryDirectory(prefix=".stage-", dir=work) as tmp:
        stage = Path(tmp)
        (stage / step["script"]).write_bytes(program)
        for i, part in enumerate(parts):
            (stage / f"input-{i}").write_bytes(part)
        command = [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", MONITOR,
                   str(step["timeout_ms"]), step["script"], *step["args"]]
        monitor = None
        try:
            # Do not lose the handle if a signal arrives while spawning.
            with defer_signals():
                monitor = subprocess.Popen(
                    command, cwd=tmp, env={"LC_ALL": "C"}, shell=False,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    pass_fds=(lock_fd,), start_new_session=True)
            data = monitor.stdout.read(DATA_LIMIT + 1)
            if len(data) > DATA_LIMIT:
                raise Failure("python stdout exceeds 8 MiB")
            status = monitor.wait()
            if status:
                raise Failure(f"python worker exit {status}")
            return data
        finally:
            if monitor is not None:
                with defer_signals():
                    monitor.stdin.close()
                    monitor.stdout.close()
                    try:
                        monitor.wait(timeout=5)
                    except subprocess.TimeoutExpired as exc:
                        raise Problem("worker cleanup pending, inspect before recovery") from exc


@contextlib.contextmanager
def locked(root):
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy("another runner holds this plan directory") from exc
        yield fd
    finally:
        os.close(fd)


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace(path, data):
    temporary = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False)
    try:
        with temporary:
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary.name, path)
        sync_directory(path.parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary.name)


def check_meta(item):
    require(isinstance(item, dict) and item.keys() == {"bytes", "sha256"}
            and type(item["bytes"]) is int and 0 <= item["bytes"] <= DATA_LIMIT
            and matches(HASH, item["sha256"]), "bad content metadata")


def validate_record(row, number, last):
    keys = {"number", "step", "try", "started", "ended", "state", "error",
            "output", "fingerprint", "evidence"}
    require(isinstance(row, dict) and row.keys() == keys and matches(ID, row["step"])
            and type(row["number"]) is int and row["number"] == number
            and type(row["try"]) is int and 1 <= row["try"] <= 6
            and isinstance(row["started"], str), "bad attempt")
    status = row["state"]
    require(status in ("running", "interrupted", "success", "failed", "cancelled"),
            "unknown state")
    if status == "running":
        require(last and row["ended"] is None, "misplaced running attempt")
    else:
        require(isinstance(row["ended"], str), "missing end time")
    if status == "success":
        check_meta(row["output"])
    else:
        require(row["output"] is None, "unexpected output")
    require(isinstance(row["error"], str), "bad error")
    evidence = row["evidence"]
    require(isinstance(evidence, dict)
            and type(evidence.get("engine")) is int
            and sha(encode(evidence)) == row["fingerprint"], "invalid fingerprint")
    config = normalize(evidence.get("config"))
    fields = {"engine", "config", "inputs", "upstream"}
    if config["op"] == "python":
        fields.add("python")
        details = evidence.get("python")
        require(isinstance(details, dict)
                and details.keys() == {"source", "runner", "runtime", "protocol"}
                and type(details["protocol"]) is int and details["protocol"] == 1
                and isinstance(details["runner"], str) and isinstance(details["runtime"], str),
                "invalid Python record")
        check_meta(details["source"])
        require(details["source"]["bytes"] <= SCRIPT_LIMIT, "invalid script size")
    require(evidence.keys() == fields, "invalid evidence fields")
    require(config == evidence["config"] and config["id"] == row["step"],
            "inconsistent config")
    require(isinstance(evidence["inputs"], list) and
            len(evidence["inputs"]) == len(config["inputs"]), "inconsistent sources")
    for source, item in zip(config["inputs"], evidence["inputs"]):
        require(isinstance(item, dict) and item.keys() == {"source", "content"}
                and item["source"] == source, "invalid source")
        if item["content"] is not None:
            check_meta(item["content"])
        else:
            require(status != "success", "missing successful input")
    deps = evidence["upstream"]
    require(isinstance(deps, dict) and deps.keys() == set(dependencies(config))
            and all(isinstance(pair, list) and len(pair) == 2
                    and all(matches(HASH, value) for value in pair)
                    for pair in deps.values()), "bad upstream")


def validate_lineage(row, latest):
    """Every attempt references the verified predecessors available at its start."""
    evidence = row["evidence"]
    for name, pair in evidence["upstream"].items():
        prior = latest.get(name)
        require(name != row["step"] and prior is not None and prior["state"] == "success"
                and pair == [prior["fingerprint"], prior["output"]["sha256"]],
                "inconsistent upstream history")
    for item in evidence["inputs"]:
        if item["source"].startswith("@"):
            require(item["content"] == latest[item["source"][1:]]["output"],
                    "inconsistent upstream content")


class Journal:
    def __init__(self, work):
        self.work = work
        self.path = work / "history.json"
        self.rows = []
        self.latest = {}
        try:
            directory(work)
        except FileNotFoundError:
            return
        try:
            doc = decode(read(self.path, LOG_LIMIT))
            require(isinstance(doc, dict) and doc.keys() == {"format", "attempts", "checksum"}
                    and type(doc["format"]) is int and doc["format"] == 1,
                    "unsupported format")
            rows = doc["attempts"]
            require(isinstance(rows, list) and len(rows) <= MAX_ATTEMPTS
                    and sha(encode(rows)) == doc["checksum"], "checksum or size mismatch")
            for i, row in enumerate(rows, 1):
                validate_record(row, i, i == len(rows))
                validate_lineage(row, self.latest)
                self.latest[row["step"]] = row
            self.rows = rows
        except (Problem, ValueError, OSError, RecursionError) as exc:
            raise Problem(f"invalid journal, preserve {work.name}: {exc}") from exc

    def packed(self):
        rows = encode(self.rows)
        return b'{"format":1,"attempts":' + rows + b',"checksum":"' + sha(rows).encode() + b'"}\n'

    def start(self, step, attempt, evidence):
        require(len(self.rows) < MAX_ATTEMPTS, "attempt limit, archive the work directory")
        if self.rows and self.rows[-1]["state"] == "running":
            self.rows[-1].update(state="interrupted", ended=now(), error="detected on restart")
        row = {"number": len(self.rows) + 1, "step": step["id"], "try": attempt,
               "started": now(), "ended": None, "state": "running", "error": "",
               "output": None, "fingerprint": sha(encode(evidence)), "evidence": evidence}
        self.rows.append(row)
        packed = self.packed()
        require(len(packed) + 1024 <= LOG_LIMIT, "journal full, archive the work directory")
        if len(self.rows) == 1 and not self.work.exists():
            # Publish the initial directory and first durable running marker together.
            with tempfile.TemporaryDirectory(dir=self.work.parent, prefix=".init-") as tmp:
                replace(Path(tmp) / self.path.name, packed)
                os.rename(tmp, self.work)
                sync_directory(self.work.parent)
        else:
            replace(self.path, packed)
        self.latest[step["id"]] = row
        return row

    def finish(self, row, status, output=None, error=""):
        row.update(state=status, output=output, ended=now(), error=error)
        replace(self.path, self.packed())


def artifact(work, name):
    return work / (name + ".out")


def display_path(path):
    """Escape only unprintable path characters in the human progress line."""
    text = str(path)
    encoding = getattr(sys.stdout, "encoding", None)
    if encoding:
        try:
            text.encode(encoding, getattr(sys.stdout, "errors", None) or "strict")
        except UnicodeEncodeError:
            return text.encode(encoding, "backslashreplace").decode(encoding)
    return text


def review(step, journal, ready, programs, trace=None):
    name = step["id"]
    old = journal.latest.get(name)
    path = artifact(journal.work, name)
    try:
        content = metadata(read(path, DATA_LIMIT))
    except FileNotFoundError:
        content = None
    if old is None:
        require(content is None, f"{name}: untracked output, move it aside")
    elif old["state"] in ("running", "interrupted", "cancelled"):
        return "interrupted", None
    elif old["state"] == "failed":
        # Retrying a known failure must never silently overwrite a user's edits.
        previous = next((r["output"] for r in reversed(journal.rows)
                         if r["step"] == name and r["state"] == "success"), None)
        if content != previous:
            return ("missing" if content is None else "modified"), None
        return "failed", None
    elif content is None:
        return "missing", None
    elif content != old["output"]:
        return "modified", None
    if any(dep not in ready for dep in dependencies(step)):
        return "blocked", None
    parts, evidence = snapshot(journal.work.parent, journal.work, step, ready, programs)
    if trace is not None:
        trace[name] = evidence
    if old and sha(encode(evidence)) == old["fingerprint"]:
        return "success", old
    if len(parts) < len(step["inputs"]):
        return "input_missing", None
    return ("stale" if old else "pending"), None


def inspect(steps, journal, programs, trace=None):
    rows = []
    ready = {}
    for name, step in steps.items():
        state, cached = review(step, journal, ready, programs, trace)
        if cached:
            ready[name] = cached
        last = journal.latest.get(name)
        rows.append({"step": name, "state": state, "last": last["number"] if last else None,
                     "error": last["error"] if last else "",
                     "output": last["output"] if last else None,
                     "path": str(artifact(journal.work, name))})
        if step["op"] == "python":
            script = step["script"]
            rows[-1]["script"] = script
            rows[-1]["sha256"] = sha(programs[script])
            rows[-1]["args"] = step["args"]
    return rows


CONFIRM_STATES = {"interrupted", "missing", "modified"}


def input_facts(step, root, trace):
    """Reuse the bytes already hashed by review. Blocked steps lack a full snapshot."""
    if trace is not None:
        return {i["source"]: i["content"] for i in trace["inputs"]
                if not i["source"].startswith("@")}
    facts = {}
    remaining = DATA_LIMIT
    for name in step["inputs"]:
        if name.startswith("@"):
            continue
        data = read_external(root, name, remaining)
        facts[name] = metadata(data) if data is not None else None
        if data is not None:
            remaining -= len(data)
    return facts


def direct_changes(step, facts, python, prior):
    """Compare observable local facts only. Never print old values or arguments."""
    changes = []
    absent = [key for key, value in facts.items() if value is None]
    if absent:
        changes.append({"code": "input_missing", "sources": absent})
    if prior is None:
        return changes
    before = prior["config"]
    fields = sorted(k for k in before.keys() | step.keys() if before.get(k) != step.get(k))
    if fields:
        changes.append({"code": "config_changed", "fields": fields})
    if prior["engine"] != ENGINE:
        changes.append({"code": "engine_changed"})
    if python is not None and "python" in prior:
        old = prior["python"]
        if old["source"] != python["source"]:
            changes.append({"code": "script_changed"})
        keys = [k for k in ("runner", "protocol", "runtime") if old[k] != python[k]]
        if keys:
            changes.append({"code": "runtime_changed", "fields": keys})
    previous = {i["source"]: i["content"] for i in prior["inputs"]}
    for code, restored in (("input_changed", False), ("input_restored", True)):
        sources = [key for key, value in facts.items()
                   if value is not None and key in previous and previous[key] != value
                   and (previous[key] is None) == restored]
        if sources:
            changes.append({"code": code, "sources": sources})
    return changes


def failure_cause(message):
    """Return a bounded label, never free-form journal text."""
    if message in ("timeout", "missing input", "SHA-256 mismatch",
                   "input changed during stability check", "python stdout exceeds 8 MiB"):
        return message
    if matches(r"python worker exit -?[0-9]{1,3}", message):
        return message
    if "CSV" in message:
        return "CSV error"
    if message.startswith("summary "):
        return "invalid integer input"
    return "inspect history"


def impact(steps, journal, programs):
    trace = {}
    rows = inspect(steps, journal, programs, trace)
    ready = {r["step"] for r in rows if r["state"] == "success"}
    facts = {k: input_facts(s, journal.work.parent, trace.get(k)) for k, s in steps.items()}
    python = {k: python_evidence(programs[s["script"]]) for k, s in steps.items()
              if s["op"] == "python"}
    prior = {(r["step"], r["fingerprint"]): r["evidence"] for r in journal.rows
             if r["state"] == "success"}

    @functools.lru_cache(maxsize=None)
    def differs(name, fingerprint, output_hash):
        # Compare against the exact revision a consumer used, not necessarily
        # the producer's latest attempt. A reverted edit can restore that revision.
        if name in ready:
            last = journal.latest[name]
            return (last["fingerprint"], last["output"]["sha256"]) != (fingerprint, output_hash)
        evidence = prior[name, fingerprint]
        if direct_changes(steps[name], facts[name], python.get(name), evidence):
            return True
        return any(differs(dep, *pair) for dep, pair in evidence["upstream"].items())

    records, confirms = [], []
    counts = {"reuse": 0, "run": 0, "recheck": 0}
    resume = False
    for row in rows:
        name, state = row["step"], row["state"]
        step = steps[name]
        last = journal.latest.get(name)
        previous = last["evidence"] if last else None
        last_state = last["state"] if last else None
        if last_state == "running":
            last_state = "interrupted"
        if state in CONFIRM_STATES:
            confirms.append(name)
        if state == "failed":
            resume = True
        reasons = []
        if last is None:
            reasons.append({"code": "never_run"})
        elif last_state == "failed":
            reasons.append({"code": "failed", "cause": failure_cause(last["error"])})
        if state in CONFIRM_STATES:
            code = {"missing": "output_missing", "modified": "output_modified",
                    "interrupted": "interrupted"}[state]
            reasons.append({"code": code})
        reasons.extend(direct_changes(step, facts[name], python.get(name), previous))
        changed, pending = [], []
        for dep in dependencies(step):
            pair = previous["upstream"].get(dep) if previous else None
            if pair and differs(dep, *pair):
                changed.append(dep)
            elif dep not in ready:
                pending.append(dep)
        if changed:
            reasons.append({"code": "upstream_changed", "steps": changed})
        if state == "success":
            action = "reuse"
            reasons = [{"code": "verified"}]
        elif state == "blocked" and not reasons:
            action = "recheck"
        else:
            action = "run"
            if not reasons:
                reasons.append({"code": "fingerprint_changed"})
        if pending:
            reasons.append({"code": "upstream_pending", "steps": pending})
        counts[action] += 1
        records.append({"step": name, "op": step["op"], "state": state, "action": action,
                        "reasons": reasons, "dependencies": dependencies(step),
                        "last": row["last"], "last_state": last_state,
                        "last_try": last["try"] if last else None,
                        "max_attempts": 1 + step["retries"]})
    approvals = [{"script": name, "sha256": sha(data)} for name, data in programs.items()]
    return {"format": 1, "counts": counts, "steps": records,
            "attempt_slots": MAX_ATTEMPTS - len(journal.rows),
            "requirements": {"command": "resume" if confirms or resume else "run",
                             "confirm": confirms, "python_review": approvals}}


def show_impact(report, as_json):
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return
    print("  ".join(f"{n} {key}" for key, n in report["counts"].items()))
    for row in report["steps"]:
        descriptions = []
        for reason in row["reasons"]:
            message = reason["code"].replace("_", " ")
            details = reason.get("sources") or reason.get("fields") or reason.get("steps")
            if details:
                message += " (" + ", ".join(details) + ")"
            if reason["code"] == "failed":
                message += (f" on try {row['last_try']} ({reason['cause']}), "
                            f"up to {row['max_attempts']} on resume")
            descriptions.append(message)
        print(f"{row['action'].upper():7} {row['step']}  " + " / ".join(descriptions))
    requirements = report["requirements"]
    print("Next command  " + requirements["command"])
    for name in requirements["confirm"]:
        print(f"CONFIRM {name} after inspecting effects and output")
    for item in requirements["python_review"]:
        print(f"REVIEW  scripts/{item['script']} sha256={item['sha256']} (approval required)")
    if report["attempt_slots"] < report["counts"]["run"]:
        print("WARNING insufficient attempt slots, archive the complete work directory first")



def timeout_handler(_signum, _frame):
    raise Failure("timeout")


@contextlib.contextmanager
def deadline(ms):
    previous = signal.signal(signal.SIGALRM, timeout_handler)
    try:
        signal.setitimer(signal.ITIMER_REAL, ms / 1000)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def execute(step, journal, ready, programs, lock_fd):
    name, work = step["id"], journal.work
    for attempt in range(1, step["retries"] + 2):
        parts, evidence = snapshot(work.parent, work, step, ready, programs)
        if step["op"] == "python":
            program = programs[step["script"]]
            require(script_snapshot(work.parent, step["script"]) == program,
                    f"{name}: script changed, review again before running")
        row = journal.start(step, attempt, evidence)
        print(f"START {name} #{row['number']} try={attempt}", flush=True)
        try:
            with deadline(step["timeout_ms"]):
                if len(parts) < len(step["inputs"]):
                    raise Failure("missing input")
                if step["stable_ms"]:
                    time.sleep(step["stable_ms"] / 1000)
                    _, current = snapshot(work.parent, work, step, ready, programs)
                    if current != evidence:
                        raise Failure("input changed during stability check")
                if step["op"] == "python":
                    data = run_script(step, program, parts, work, lock_fd)
                else:
                    data = operate(step, parts, evidence["inputs"])
                require(len(data) <= DATA_LIMIT, "output too large")
                output = metadata(data)
            replace(artifact(work, name), data)
        except Failure as exc:
            journal.finish(row, "failed", error=str(exc))
            print(f"FAIL  {name} {exc}", flush=True)
            if attempt > step["retries"]:
                return None
            time.sleep(step["retry_ms"] / 1000)
        except KeyboardInterrupt:
            journal.finish(row, "cancelled", error="cancelled by signal")
            raise
        else:
            journal.finish(row, "success", output)
            print(f"DONE  {name} {output['sha256'][:12]} {display_path(artifact(work, name))}", flush=True)
            return row


def run(steps, journal, rows, args, programs, lock_fd):
    confirms = set(args.confirm)
    require(confirms <= steps.keys(), "unknown step to confirm")
    for item in rows:
        name, state = item["step"], item["state"]
        if state in CONFIRM_STATES:
            require(name in confirms, f"{name}: {state}. Inspect and resume with --confirm {name}")
        if state == "failed":
            require(args.action == "resume", f"{name}: failed. Review history and use resume")
    ready = {}
    for name, step in steps.items():
        state, cached = review(step, journal, ready, programs)
        if cached:
            print(f"SKIP  {name} verified", flush=True)
            ready[name] = cached
            continue
        if state in CONFIRM_STATES:
            require(name in confirms, f"{name}: {state}. Inspect and resume with --confirm {name}")
        result = execute(step, journal, ready, programs, lock_fd)
        if not result:
            return 1
        ready[name] = result
    return 0


def cancel(_signum, _frame):
    raise Cancel()


def display(rows, action, as_json):
    if as_json:
        if action == "history":
            rows = [dict(item, state="interrupted") if item["state"] == "running"
                    else item for item in rows]
        print(json.dumps(rows, indent=2, sort_keys=True))
        return
    for item in rows:
        state = item["state"]
        if action == "history":
            label = "interrupted" if state == "running" else state
            print(f"#{item['number']} {item['started']} {item['step']} "
                  f"try={item['try']} {label} {item['error']}".rstrip())
        else:
            if action == "dry-run":
                label = {"success": "SKIP", "blocked": "RECHECK", "failed": "RESUME",
                         "missing": "CONFIRM", "modified": "CONFIRM",
                         "interrupted": "CONFIRM"}.get(state, "RUN")
                print(f"{label:8} {item['step']} {state}")
                if "script" in item:
                    print(f"         REVIEW scripts/{item['script']} sha256={item['sha256']} "
                          f"args={json.dumps(item['args'])}")
            else:
                print(f"{state:14} {item['step']} {item['error']}".rstrip())


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.set_defaults(confirm=[])
    commands = parser.add_subparsers(dest="action", required=True)
    for action, help_text in [
        ("validate", "check syntax, limits and dependencies"),
        ("dry-run", "preview a run without writing"),
        ("plan", "explain reuse, reruns and recovery requirements without executing"),
        ("status", "verify current inputs, outputs and checkpoints"),
        ("history", "show attempts in order"),
        ("run", "start or update a job, stopping at the first failure"),
        ("resume", "retry failures and continue explicitly confirmed repairs"),
    ]:
        cmd = commands.add_parser(action, help=help_text, allow_abbrev=False)
        cmd.add_argument("plan", type=Path, help="trusted local plan.json (review all scripts and arguments)")
        if action in ("status", "dry-run", "history", "plan"):
            cmd.add_argument("--json", action="store_true", help="print detailed JSON")
        if action in ("run", "resume"):
            cmd.add_argument("--allow-python", action="append", default=[], metavar="NAME.py=SHA256",
                             help="approve a reviewed local script for this run only (repeatable)")
        if action == "resume":
            cmd.add_argument("--confirm", action="append", default=[], metavar="ID",
                             help="allow rerunning interrupted or damaged step ID (repeatable)")
    args = parser.parse_args()
    path = args.plan
    require(matches(r"[a-z0-9][a-z0-9_-]{0,63}\.json", path.name),
            "plan name must be a lowercase slug ending in .json")
    work = path.parent / (".checkpoint-" + path.stem)
    with locked(path.parent) as lock_fd:
        if args.action == "history":
            display(Journal(work).rows, args.action, args.json)
            return 0
        steps = plan(path)
        if args.action == "validate":
            print("OK " + " -> ".join(steps))
            return 0
        programs = load_scripts(steps, path.parent, getattr(args, "allow_python", None))
        journal = Journal(work)
        if args.action == "plan":
            show_impact(impact(steps, journal, programs), args.json)
            return 0
        rows = inspect(steps, journal, programs)
        if args.action in ("status", "dry-run"):
            display(rows, args.action, args.json)
            return 0
        return run(steps, journal, rows, args, programs, lock_fd)


if __name__ == "__main__":
    # An inherited SIG_IGN can auto-reap the monitor. Popen.wait() then
    # treats the missing exit status as zero, even for partial failed output.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, cancel)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("cancelled, inspect status before resuming", file=sys.stderr)
        sys.exit(130)
    except Busy as exc:
        print(f"busy: {exc}", file=sys.stderr)
        sys.exit(3)
    except (Problem, OSError, ValueError, RecursionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)
