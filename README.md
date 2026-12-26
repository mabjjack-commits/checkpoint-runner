# checkpoint-runner

[简体中文](README.zh-CN.md) · MIT · Python 3.9+ · macOS and Linux

Finish a small batch after an interruption. This single-file CLI records each attempt, hashes the bytes it actually uses, and rechecks completed steps before skipping them. It runs a local JSON dependency graph one step at a time. The seven built-in operations cover checksums, CSV extraction, filtering, concatenation and integer summaries. No package installation, daemon, network, shell or external programs.

## Try it with synthetic data

Run these commands from the project root. For your own jobs, copy `checkpoint_runner.py` anywhere and pass a path to a trusted plan.

```sh
python3 -I checkpoint_runner.py validate examples/trials.json
python3 -I checkpoint_runner.py dry-run examples/trials.json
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
