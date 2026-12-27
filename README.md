# checkpoint-runner

[简体中文](README.zh-CN.md) · MIT · Python 3.9+ · macOS and Linux

Finish a small batch after an interruption. This single-file CLI records each attempt, hashes the bytes it actually uses, and rechecks completed steps before skipping them. It runs a local JSON dependency graph one step at a time. The seven built-in operations cover checksums, CSV extraction, filtering, concatenation and integer summaries. The built-ins use only the standard library and run offline. You can opt in to [explicitly approved Python scripts](#opt-in-to-a-trusted-local-python-script).

## Try it with synthetic data

Run these commands from the project root. For your own jobs, copy `checkpoint_runner.py` anywhere and pass a path to a trusted plan.

```sh
python3 -I checkpoint_runner.py validate examples/trials.json
python3 -I checkpoint_runner.py plan examples/trials.json
python3 -I checkpoint_runner.py run examples/trials.json
cat examples/.checkpoint-trials/stats.out
python3 -I checkpoint_runner.py run examples/trials.json
python3 -I checkpoint_runner.py status examples/trials.json --json
```

The [trials plan](examples/trials.json) checks a known CSV checksum, extracts `latency_ms` from the verified bytes, summarizes the column and writes a manifest. Four measurements sum to 136. The two middle values are 27 and 36. On the second run all four steps say `SKIP`. The [batch example](examples/batch.json) has independent branches. Change `times.txt` in a scratch copy to see `seed` and `hits` reused.

**Practice a failed run.** Start with a clean copy of the examples. The missing file causes three attempts, each recorded separately. Inspect the history, supply the synthetic input and resume. The completed `seed` is reused.

```sh
python3 -I checkpoint_runner.py run examples/failure.json   # expected exit 1
python3 -I checkpoint_runner.py history examples/failure.json --json
printf '9\n10\n' > examples/inputs/arrival.txt
python3 -I checkpoint_runner.py resume examples/failure.json
```

**Practice a cancellation.** Press Ctrl-C after `START stats` during its five-second stability check. Review the history and any output before confirming that step. Leave the resumed job running for five seconds.

```sh
python3 -I checkpoint_runner.py run examples/interruption.json
python3 -I checkpoint_runner.py status examples/interruption.json
python3 -I checkpoint_runner.py history examples/interruption.json
python3 -I checkpoint_runner.py resume examples/interruption.json --confirm stats
```

## Explain what will change before resuming

Use `plan` when you need to decide which results are still valid. In a fresh scratch copy, run `examples/batch.json` once, then change one measurement in `examples/inputs/times.txt`. Leave `events.txt` unchanged.

```sh
python3 -I checkpoint_runner.py plan examples/batch.json
python3 -I checkpoint_runner.py plan examples/batch.json --json
```

```text
2 reuse  3 run  0 recheck
REUSE   seed  verified
RUN     merge  input changed (times.txt)
RUN     stats  upstream changed (merge)
REUSE   hits  verified
RUN     manifest  upstream changed (stats)
Next command  run
```

- **REUSE** means the latest success, current fingerprint and output bytes passed the same checks used by the runner.
- **RUN** means a step needs an attempt if reached. Reasons include a first run, changed source bytes or settings, a different script or runtime, an earlier failure and output damage. Inputs are hashed even when size and mtime stay the same. A missing input may still cause the attempt to fail.
- **RECHECK** means an upstream result has to be observed first. For example, removing only `merge.out` requires confirmation to rebuild `merge`. If the repaired output and fingerprint match, `stats` can still be skipped. The comparison uses the producer revision each consumer actually saw, so reverting a change before a consumer runs can also restore a cache hit.

`plan --json` returns a format-1 object. `steps` follows execution order. Each entry separates current `state` from projected `action` and gives structured `reasons`, direct dependencies, the last attempt number, retry index and the configured attempt budget. A `blocked` step can already be a definite `run`. `counts` summarizes actions. `requirements` names the command, the steps requiring explicit confirmation and every Python program requiring review. `attempt_slots` counts available history entries. Byte limits can bind earlier. Plan output omits argument values, literal text and absolute paths. Step IDs, filenames, script hashes and changed field names remain visible.

The report never runs, imports or approves a plan's programs. It reads scripts and declared inputs, including local inputs of blocked steps, and uses the directory lock. It creates no work directory, repairs no files and leaves even an abandoned running marker untouched. An invalid journal, unsafe path or invalid plan fails with exit 2. A busy directory returns 3. Exit 0 describes a completed inspection. No result, lock or permission is reserved for the next invocation. Recheck the report after edits. A prior failure, changed environment, resource limit or external side effect can still prevent progress.

**Upgrading to 1.2.1.** A launcher that ignored `SIGCHLD` could cause earlier versions to record a failed Python worker’s partial output as successful and reuse it downstream. The CLI now restores normal child exit reporting. Existing histories remain readable. Verified built-in steps independent of Python can still be reused. Earlier Python steps show `runtime_changed` for `runner` and must run again if reached. Before authorizing them, inspect prior outputs and any external effects. Old files can remain on disk even after a failed update.

**Caller exit status.** If the calling process itself ignores `SIGCHLD`, it may still report exit 0 for a failed CLI. Restore the default disposition in the caller before launching the CLI and waiting for it.


## Write a plan

Save a UTF-8 file named `job.json` with data in a sibling `inputs/` directory. This example processes two lists of integer measurements.

```json
{
  "version": 1,
  "steps": [
    {"id": "join", "op": "concat", "inputs": ["one.txt", "two.txt"], "retries": 2},
    {"id": "stats", "op": "summary", "inputs": ["@join"]},
    {"id": "report", "op": "digest", "inputs": ["@stats"], "needs": ["join"]}
  ]
}
```

`@join` consumes `join.out` and creates a dependency. `needs` adds ordering and fingerprint dependencies without passing data. Forward references work. Dependencies are visited before their consumers in declaration order. The runner rejects unknown fields, duplicate keys or IDs, invalid paths, missing dependencies and cycles. Try `python3 -I checkpoint_runner.py validate examples/cycle.json` for an intentional error.

| Operation | Inputs | Output and required settings |
| --- | --- | --- |
| `write` | 0 | Exact UTF-8 `text`, useful for fixtures |
| `concat` | 1–16 | Bytes in input order, no added separator |
| `digest` | 1–16 | JSON list of source, byte count and SHA-256 per input |
| `verify` | 1 | Pass through the original bytes only if they match the lower-case `sha256` |
| `filter` | 1 | LF-delimited lines containing the literal UTF-8 `contains` string, preserving line endings |
| `column` | 1 | Extract named `column` from UTF-8 CSV, one value per line. Unique header names, one record per physical line, at most 64 KiB per line and 100,000 data rows |
| `summary` | 1 | JSON count, sum, min, max and both middle values. Ignore blank lines. Accept 1–100,000 signed integers, 1–18 digits per line |

`contains` and `column` take 1–256 UTF-8 bytes. All steps accept these integer settings.

| Key | Default | Allowed | Effect |
| --- | ---: | ---: | --- |
| `retries` | 0 | 0–5 | Additional attempts after an operation failure |
| `retry_ms` | 250 | 0–60000 | Fixed delay before each retry. Each attempt rereads inputs |
| `stable_ms` | 0 | 0–60000 | Wait, then compare input snapshots. A change fails the attempt |
| `timeout_ms` | 30000 | 1–300000 | Per-attempt timer for stability checks, computation and output hashing |

Timeouts use POSIX signals. Initial reads, locking, retry delays and durable disk commits are outside that timer. A blocked kernel call or long C operation can delay delivery. Keep inputs on a local disk and publish them atomically. Stability checks compare two observations and cannot guarantee a consistent snapshot across the whole job.

## Opt in to a trusted local Python script

**Disabled by default. This is not a sandbox.** A script runs as your account. It can use your files, network and installed programs. Read the entire plan, every script and every argument first. Never run an untrusted plan, including one that points at a familiar script. A hash verifies which bytes will run. It says nothing about whether they are safe.

The [example plan](examples/python.json) passes three integer measurements to [scale.py](examples/scripts/scale.py), then summarizes its output. Inspect both files and compare the reviewed script with the digest below. Do not automatically derive approvals from a plan or from the current contents of a file.

```sh
python3 -I checkpoint_runner.py dry-run examples/python.json
python3 -I checkpoint_runner.py run examples/python.json   # expected exit 2, no steps started
python3 -I checkpoint_runner.py run examples/python.json \
  --allow-python scale.py=8d89a78e42f73ffb84fdd082c22c6c95d56fd614c515ee0835a503754229c68f
cat examples/.checkpoint-python/stats.out
```

The output has count 3 and sum 600. The same approved run again skips all three steps. A script step looks like this inside `steps`.

```json
{"id":"scaled","op":"python","script":"scale.py","args":["10"],"inputs":["@measure"]}
```

- Place each reviewed, standalone script in `scripts/` beside the plan. Use a single regular file matching `[a-z][a-z0-9_-]{0,63}\.py`, at most 256 KiB. No links, interpreter selection, command strings, shell expansion, automatic downloads or install hooks.
- On every `run` and `resume` supply exactly one `--allow-python NAME.py=SHA256` per distinct program, including cached steps. Missing, extra, duplicate or wrong approvals stop before the first step. Approval applies to that file's bytes throughout this invocation. It does **not** approve the safety of arguments. Run `dry-run` to inspect names, hashes and arguments. Preview and status read scripts without executing them.
- The same interpreter runs a private copy of the reviewed bytes with `-I -S -B -X utf8`. The argument list accepts up to 32 literal UTF-8 strings of 1,024 bytes each, with no NUL. Site packages and local module search are disabled. The supplied environment contains only `LC_ALL=C`. The runtime may add platform defaults. Arguments are visible in process listings, preview and history. Keep secrets out.
- Each attempt has a fresh private working directory. Declared inputs (0–16) appear as `input-0`, `input-1` and so on in order. Standard input reads the first copy or immediate EOF. A script that expects a filename can receive `"input-0"` in `args`. Use stdout for one binary or text result. Stderr is discarded. A nonzero exit, timeout or stdout above 8 MiB fails the attempt and preserves any earlier output. An exit code alone does not identify a script exception. Debug reviewed code separately with synthetic inputs.
- The fingerprint includes script SHA-256 and size, normalized configuration with literal arguments, input and upstream hashes, Python implementation and version, runner version and protocol revision. Changing the script invalidates the old approval. Changing arguments invalidates the cache. Undeclared host state, time and network responses are invisible to the cache. Use deterministic programs and declare all data dependencies. The historical record stores script metadata. Retain the source yourself.

**Recovery and side effects.** The timeout includes staging, startup and script execution. Cleanup can take additional time. A short-lived monitor retains the directory lock and watches a pipe from the runner. On cancellation, timeout or runner death it attempts to stop the script's process group and reap its leader. Ordinary descendants are stopped even after success. Never detach children, start services or depend on background work. A detached process, killing the monitor itself or an uninterruptible OS operation can defeat cleanup. Crashes can leave temporary directories containing copies of inputs and code. There are no CPU, memory, network or arbitrary filesystem quotas.

Execution is at least once. Failed scripts, timed-out attempts and interrupted attempts can already have changed the host. Keep `retries` at 0 unless repeating the operation is safe. Inspect any external effects before `resume`. An interrupted script requires **both** a fresh approval and `--confirm ID`. Neither flag rolls back side effects. Built-in-only 1.0 journals remain reusable. Keep a backup before adding Python steps because 1.0 cannot read the new step records.


## Know when to resume

`validate` checks the plan only. `status`, `dry-run` and `history` support `--json` and write no state. `history` works even if the plan contents are now invalid. `dry-run` reports `RECHECK` for downstream decisions that depend on future results. `run` and `resume` stop at the first exhausted step.

| Current status | What happens next |
| --- | --- |
| `success` | Verified. A repeat run leaves the output and history untouched |
| `pending` / `stale` | New step or changed fingerprint. `run` computes it |
| `blocked` | A dependency needs attention first. Rechecked when ready |
| `input_missing` | A declared file is absent. Running applies the configured retry policy |
| `failed` | Review the reason, fix the problem and use `resume` for a fresh attempt budget |
| `interrupted` | A cancelled or abandoned attempt has uncertain effects. Inspect it and use `resume --confirm ID` |
| `missing` / `modified` | A recorded output is gone or changed. Restore the original bytes or explicitly authorize replacement with `resume --confirm ID` |

Put the plan path after the command and repeat `--confirm ID` for every affected step. Confirmation permits a repair for this invocation only. It never forces an unchanged success to run again. The runner refuses untracked output files. Move them aside first. An old output can survive a failed update. Check status before using it.

Exit codes are `0` for a completed command (including reports of unhealthy states), `1` for exhausted attempts, `2` for plan, storage, integrity or confirmation problems, `3` for a busy directory, and `130` for handled Ctrl-C or SIGTERM. A hard kill has the operating system's signal exit status.

## What is saved

For `job.json` the runner owns `.checkpoint-job/`. Each `ID.out` holds the latest published bytes. `history.json` records numbered attempts, UTC times, retry index, normalized configuration including literal text, input hashes and sizes, upstream fingerprints and hashes, errors and successful output metadata. Missing inputs have null content. Keep original inputs and the plan under your own version control for exact replay. Historical output bytes and source files are not archived.

Each fingerprint covers the operation version, normalized step, actual input contents and upstream fingerprints and output hashes. Changing a retry setting also invalidates dependents. An identical repair can leave downstream results reusable. The cache considers each step's latest attempt. Filesystem timestamps never decide a hit.

The runner takes a nonblocking advisory lock on the plan directory, including for readers. Competing commands in that directory exit immediately. It commits a running marker, atomically replaces the output, then commits success. Each replacement uses a same-directory temporary file, file sync, rename and directory sync. A leftover running marker under a newly acquired lock means interruption. Its recorded end time, when filled in, is the discovery time. A crash may leave ignored temporary files.

**At-least-once execution.** A process can die after writing output and before recording success. Retrying can repeat work. Built-ins only publish local files. Treat a confirmed repair as permission to replace them and reconcile any downstream side effects yourself. No exactly-once delivery or machine power-loss guarantee is provided.

## Scope and limits

- Use a private, trusted local plan directory and trusted ancestors. No hostile concurrent writers, network shares or Windows. This tool cannot sandbox an attacker. It rejects symlinks, hard-linked files and special files at its managed paths. The advisory lock coordinates cooperating runners only.
- Plan names match `[a-z0-9][a-z0-9_-]{0,63}\.json`, IDs match `[a-z][a-z0-9_-]{0,39}` and plain input names match `[a-z0-9][a-z0-9._-]{0,99}`. No subdirectories, scanning or configurable output paths. Review plans before use. Input bytes can appear in outputs. Keep secrets out of plans and history.
- Up to 64 KiB per plan, 64 steps, 8 MiB of combined inputs per step and 8 MiB per output. History stops at 1,000 attempts or 8 MiB, reserving room for the current result. The whole journal is rewritten per transition. Use this for small batches.
- The journal checksum and schema checks detect accidental damage. They do not authenticate a writer or detect an older, valid copy. If the journal is missing inside an existing work directory, corrupt or full, keep the directory intact. Restore a known good complete backup or archive the whole directory and intentionally start over. Removing the entire directory or renaming the plan starts a new job.

## Test

```sh
python3 -I -B -m unittest discover -s tests -v
```

Tests launch the actual CLI in fresh synthetic directories, including signal termination, corruption and lock contention. [Verification notes](VERIFICATION.md) list local evidence and untested boundaries. The GitHub Actions workflow uses a standard Ubuntu runner and its bundled Python.
