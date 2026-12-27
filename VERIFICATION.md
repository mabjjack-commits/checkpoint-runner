# Local verification · 1.2.1

On 2026-12-27 UTC, CPython 3.12.16 on Linux passed 49 CLI tests. The new regression starts the CLI through a launcher that ignores `SIGCHLD`. A script prints partial output and exits 17. The runner exits 1, records a failed attempt, retains the last good output and stops before the consumer. The same test on 1.2.0 reproduced an incorrect success.

To reproduce with the standard library and verify the source archive, run these commands from a fresh checkout.

```sh
python3 -I -B -m unittest discover -s tests -v
python3 -I tools/package.py
(cd dist && shasum -a 256 -c checkpoint-runner-1.2.1.zip.sha256)
```

Packaging uses an explicit list of 22 files, fixed metadata and uncompressed ZIP entries. History, outputs, temporary files, personal inputs and the build directory are excluded. The SHA-256 sidecar supports byte comparison when both files come from a trusted source.

## Earlier evidence · 1.2.0

On 2026-12-26 UTC, CPython 3.9.6 on macOS arm64 passed 48 black-box tests. The following results and file hashes describe that earlier version.

### Read-only impact reports

The ten tests in `tests/test_plan.py` launch `plan` and compare the decisions with actual CLI runs. They cover fresh jobs, changed leaf settings, same-size input changes with preserved timestamps, shared dependencies, restored files, retry budgets, invalid histories, lock contention, a real SIGKILL, script denial and unexposed argument values. The file checks compare bytes, inodes, modes and modification times on synthetic trees. A new plan creates no work directory.

- Seed 7403 gives 14 steps and ten rounds of source changes. A separate reachability calculation agreed with all 140 decisions and subsequent execution.
- An independent local acceptance driver used seed 271828 for four mixed graphs of 12 steps. Each graph went through eight rounds including output repair. The driver checked all 384 projected decisions and independently produced expected artifact bytes. The local driver and run logs are excluded from the source ZIP.
- Both original Mac suites passed separately, 22 tests at `e499e66` and 38 at `f3283ba`. For each earlier version, 1.2 reused nine built-in results without changing either journal and resumed a three-attempt failure after the missing input arrived. For a 1.1 Python plan the report correctly flagged the runner revision and downstream impact. An unapproved run stopped before changing any files.
- The report permits uncertainty. A restored producer can supply exactly the result its consumer used previously. The consumer is listed for rechecking until publication. A step is never executed as a prediction.


### Python step checks

All 22 original tests are unchanged. The 16 additional tests launch the real CLI using only self-authored synthetic Python programs in fresh temporary directories.

| Scenario | Observed behavior |
| --- | --- |
| Default denial | Missing, wrong, duplicate or partial approvals stopped before even the first built-in step. Preview and history did not execute scripts |
| Script replacement | A changed script invalidated the old approval. A replacement during an upstream step was refused before starting the program |
| Literal arguments and input copies | Spaces, punctuation, Unicode and empty arguments round-tripped. Changing a temporary input left the original file and upstream artifact untouched |
| Environment | The worker saw none of the synthetic token, HOME, PATH or PYTHONPATH variables supplied to the runner |
| Failure and output | Exit 17 was retried once. Partial output and stderr were not published. Exactly 8 MiB succeeded and one extra byte failed without replacing the old result |
| Process lifetime | A real child held a marker lock. Timeout, SIGINT, SIGTERM, runner SIGKILL and normal program exit all released it. Recovery after interruption required both the script approval and step confirmation |
| Replay | The reviewed `scale.py` plan produced three values summing to 600. A repeat skipped three steps. Changes to code, arguments and inputs invalidated the dependent step |
| Compatibility | A separate local replay used the original 1.0.0 CLI to create journals for `batch.json` and `trials.json`. Version 1.2.0 skipped all nine verified steps and left both journals byte-identical |

This evidence covers cooperative process groups on the test Mac. Detached descendants, killing the monitor itself, hostile scripts and abrupt machine power loss are outside the guarantees. The script protocol does not sandbox code or cap general host resource usage.


### Built-in results

| Scenario | Result |
| --- | --- |
| Fresh `trials.json` | Dry run created no work directory. Four steps completed. The next run verified and skipped all four without changing history |
| `cycle.json` | Exit 2 with `first -> second -> first` |
| `failure.json` | Three missing-input failures and exit 1. Supplying `9` and `10` on separate lines and resuming reused `seed` |
| `interruption.json` | The test driver killed the process with SIGKILL after `START stats`. Status showed `success`, `interrupted`, `blocked`. Plain resume exited 2. Confirming `stats` skipped `seed` and completed the remaining steps |
| Lock contention | Competing run, resume, status and dry-run commands exited 3 and left the journal intact |
| Content changes | Same size and mtime with different bytes invalidated the affected branch. A changed setting propagated even when the output bytes were the same |
| Journal damage | Truncation, edited bytes, invalid metadata, invalid encoding, missing journal and size overflow stopped execution without resetting state |
| Other CLI checks | SIGINT, SIGTERM, timeouts, successful retry, checksum rejection, changed or missing outputs, CSV bounds, unsafe paths, special files and attempt limits |

Expected `examples/.checkpoint-trials/stats.out` including a trailing LF

```json
{"count":4,"max":48,"median_high":36,"median_low":27,"min":25,"sum":136}
```

| File | SHA-256 |
| --- | --- |
| `checkpoint_runner.py` | `41ca34f71043d75fbb0fe23b9cdcc783ff46cb7b7af44fb4ec9098c48f4cbe1a` |
| `tests/test_cli.py` | `70ce0af8d0754613cdf0df7f761c40d3f2e3587e62c7d1d372084f6e87b5f9fa` |
| `tests/test_plan.py` | `9ba3b01af22aa57930842134668b17038bf5ddea908c641df96a680b5d6ddca6` |
| `tests/test_python.py` | `fc2a61a9b96f82122f7d32c964e16f96f423c986902df088cec32895de1dc819` |
| `examples/scripts/scale.py` | `8d89a78e42f73ffb84fdd082c22c6c95d56fd614c515ee0835a503754229c68f` |
| `examples/.checkpoint-python/stats.out` | `ab54305781e0c1516749f95cc4e7d7868d33dd46eab9ed03da10f2be3a2edce7` |
| `examples/.checkpoint-trials/stats.out` | `ceade751f259a3bf712f8bcd35c85923482f328c6114e388770f3f7d77bfce84` |

The tests cover actual process termination and simulate an uncertain output before resumption. They do not cut power to a machine or interrupt every individual filesystem instruction. Linux CI is configured separately. These results cover the local Mac only.
