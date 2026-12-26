# Local verification · 1.0.0

On 2026-12-26 UTC, CPython 3.9.6 on macOS arm64 passed 22 black-box tests. The tests invoke the public CLI with synthetic files. No third-party dependencies are required.

```sh
python3 -I -B -m unittest discover -s tests -v
python3 -I tools/package.py
(cd dist && shasum -a 256 -c checkpoint-runner-1.0.0.zip.sha256)
```

Packaging uses an explicit list of 18 files, fixed metadata and uncompressed ZIP entries. History, outputs, temporary files, personal inputs and the build directory are excluded. The SHA-256 sidecar supports byte comparison when both files come from a trusted source.

## Observed results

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
| `checkpoint_runner.py` | `044205b68c9af91a9a0db1417d61d942c685f27e6143541aaea3a1a63267fdd8` |
| `tests/test_cli.py` | `70ce0af8d0754613cdf0df7f761c40d3f2e3587e62c7d1d372084f6e87b5f9fa` |
| `examples/.checkpoint-trials/stats.out` | `ceade751f259a3bf712f8bcd35c85923482f328c6114e388770f3f7d77bfce84` |

The tests cover actual process termination and simulate an uncertain output before resumption. They do not cut power to a machine or interrupt every individual filesystem instruction. Linux CI is configured separately. These results cover the local Mac only.
