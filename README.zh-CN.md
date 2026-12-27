# checkpoint-runner

[English](README.md) · MIT · Python 3.9+ · macOS 与 Linux

在本地跑一批实验时，如果其中一步中断，可以保留已完成的结果，从出问题的步骤继续。这个单文件命令行工具按依赖关系串行执行 JSON 计划。它对实际读取的内容计算摘要，逐次记录尝试，复用前重新核对输入和输出。七种内置操作覆盖文件校验、CSV 列提取、筛选、拼接和整数统计。内置操作完全离线，只使用标准库。还可选择[显式启用可信本地 Python 脚本](#显式启用可信本地-python-脚本)。

## 用合成数据试跑

在项目根目录执行以下命令。处理自己的任务时，也可以只复制 `checkpoint_runner.py`，再指定可信计划文件的路径。

```sh
python3 -I checkpoint_runner.py validate examples/trials.json
python3 -I checkpoint_runner.py plan examples/trials.json
python3 -I checkpoint_runner.py run examples/trials.json
cat examples/.checkpoint-trials/stats.out
python3 -I checkpoint_runner.py run examples/trials.json
python3 -I checkpoint_runner.py status examples/trials.json --json
```

[实验示例](examples/trials.json)先校验 CSV 的已知摘要，再从校验过的字节中提取 `latency_ms`，生成统计结果和摘要清单。四个值的总和为 136，排序后中间两个值为 27 和 36。第二次运行会显示四次 `SKIP`。[批处理示例](examples/batch.json)有两条独立分支。在练习副本中修改 `times.txt`，再次运行即可看到 `seed` 与 `hits` 仍然复用。

**练习失败后继续。** 在全新的示例副本中，缺少的文件会导致三次尝试，历史中各有一条记录。检查后补上合成输入，再执行 `resume`。已完成的 `seed` 会跳过。

```sh
python3 -I checkpoint_runner.py run examples/failure.json   # 预期退出码为 1
python3 -I checkpoint_runner.py history examples/failure.json --json
printf '9\n10\n' > examples/inputs/arrival.txt
python3 -I checkpoint_runner.py resume examples/failure.json
```

**练习中断后恢复。** 看到 `START stats` 后，趁五秒稳定性检查期间按 Ctrl-C。查看历史与已有输出，确认允许重新执行该步骤后再恢复。这次等待五秒让它完成。

```sh
python3 -I checkpoint_runner.py run examples/interruption.json
python3 -I checkpoint_runner.py status examples/interruption.json
python3 -I checkpoint_runner.py history examples/interruption.json
python3 -I checkpoint_runner.py resume examples/interruption.json --confirm stats
```

## 恢复前查看变更影响

想知道哪些结果还有效，可以先执行 `plan`。在新的练习副本中运行一次 `examples/batch.json`，随后只改动 `examples/inputs/times.txt` 中的一个测量值，保留 `events.txt` 原样。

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

- **REUSE 可复用**。最近一次尝试成功，当前指纹和实际输出通过了与执行器相同的校验。
- **RUN 需要执行**。如果运行能到达这一步，就需要尝试。原因可以是从未运行、输入或配置变化、脚本或运行环境变化、前次失败、输出损坏等。即使文件大小和修改时间相同，也会检查内容。输入缺失时仍可能执行失败。
- **RECHECK 待复核**。需要先观察上游的新结果。例如只有 `merge.out` 丢失时，先确认重建 `merge`，如果修复后的指纹与输出均相同，`stats` 依然能跳过。报告会对照下游实际使用过的那一版上游记录。因此，在下游尚未执行时撤回上游改动，也可能恢复缓存命中。

`plan --json` 输出 `format` 为 1 的对象。`steps` 按执行顺序排列，分别给出当前状态 `state`、预计动作 `action`、结构化原因 `reasons`、直接依赖、最近尝试序号、轮内次数及配置的尝试上限。即使当前状态是 `blocked`，也可能已能确定必须执行。`counts` 统计各类动作。`requirements` 给出后续命令、需要逐项确认的步骤，以及每次必须审阅的全部 Python 程序。`attempt_slots` 是剩余记录条数，字节上限可能先达到。报告省略参数值、字面文本及绝对路径，仍显示步骤 ID、文件名、脚本摘要与变化的字段名。

预检只读，不执行、导入或批准计划中的脚本。它会读取脚本及声明的输入，包括受阻步骤的本地输入，并使用目录锁。预检不会建立工作目录、修复文件或改写遗留的运行中标记。无效记录、不安全路径或非法计划返回 2，目录忙返回 3。返回 0 只代表检查完成。报告不会为后续调用预留结果、锁或权限。有改动请重新检查。前序失败、外部环境变化、资源限制或副作用仍可能让任务无法完成。

**升级至 1.2.1。** 若启动器忽略了 `SIGCHLD`，旧版可能把失败脚本的部分输出记成成功，导致下游继续复用。新版 CLI 恢复正常的子进程退出状态收集。旧历史仍可读取，不依赖 Python 的内置步骤通过核对后仍可复用。旧版 Python 步骤会显示 `runtime_changed` 和 `runner`，执行到该步骤时需要重跑。请先核查旧输出和外部副作用，再决定是否授权。更新失败后磁盘上仍可能留有旧文件。

**调用方退出码。** 如果调用进程自身忽略 `SIGCHLD`，即使 CLI 失败，调用方仍可能误报退出码 0。请在调用进程中恢复该信号的默认处理，再启动 CLI 并等待它退出。


## 编写计划

将下面的 UTF-8 JSON 存为 `job.json`，把两个整数列表放在计划旁的 `inputs/` 目录。每个列表一行一个数。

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

`@join` 既读取 `join.out`，也建立依赖。`needs` 只增加顺序与指纹依赖，不传递数据。允许引用后面声明的步骤。执行器按声明顺序访问步骤，先递归完成依赖。未知字段、重复键或 ID、非法路径、不存在的依赖和环都会报错。运行 `python3 -I checkpoint_runner.py validate examples/cycle.json` 可以查看环路错误。

| 操作 | 输入数 | 输出与必填字段 |
| --- | --- | --- |
| `write` | 0 | 原样写入 UTF-8 `text`，适合构造样本 |
| `concat` | 1–16 | 按输入顺序拼接字节，不插入分隔符 |
| `digest` | 1–16 | JSON 清单，逐项列出来源、字节数与 SHA-256 |
| `verify` | 1 | 实际摘要匹配小写 `sha256` 时，原样输出已校验的字节 |
| `filter` | 1 | 保留含有 UTF-8 字面量 `contains` 的行。按 LF 分行，保留行尾 |
| `column` | 1 | 从 UTF-8 CSV 提取名为 `column` 的列，每行一个值。表头不可重复，每条记录占一个物理行，每行最多 64 KiB，最多 10 万条数据 |
| `summary` | 1 | 输出 JSON，含数量、总和、最小值、最大值及中间两个值。跳过空白行，接受 1–10 万个整数，每行 1–18 位数字，可带正负号 |

`contains` 和 `column` 的长度限 1–256 个 UTF-8 字节。所有步骤都可以设置以下整数参数。

| 参数 | 默认值 | 范围 | 用途 |
| --- | ---: | ---: | --- |
| `retries` | 0 | 0–5 | 操作失败后额外尝试的次数 |
| `retry_ms` | 250 | 0–60000 | 重试前固定等待时间，每次重读输入 |
| `stable_ms` | 0 | 0–60000 | 等待后再比对一次输入，发现变化则本次失败 |
| `timeout_ms` | 30000 | 1–300000 | 单次稳定性检查、计算与输出摘要的总时限 |

超时使用 POSIX 信号。首次读取、获取锁、重试间隔、落盘提交不计入时限。阻塞的系统调用或耗时的 C 操作可能延迟信号响应。请使用本地磁盘，并用原子替换交付输入。稳定性检查只比较两个时间点，不能保证整个任务读取同一时刻的数据。

## 显式启用可信本地 Python 脚本

**默认关闭。这里没有沙箱。** 脚本以你的账号运行，可以访问宿主机的文件、网络和已安装程序。请先逐项审阅完整计划、脚本内容及参数。即使脚本本身熟悉，也不要执行不可信的计划。摘要只能确认执行了哪份代码，无法判断它是否安全。

[脚本示例](examples/python.json)将三条整数测量值交给 [scale.py](examples/scripts/scale.py) 放大十倍，然后统计输出。先检查这两个文件，再核对已审阅脚本的摘要。不要自动把计划或当前磁盘文件的摘要转换成执行许可。

```sh
python3 -I checkpoint_runner.py dry-run examples/python.json
python3 -I checkpoint_runner.py run examples/python.json   # 预期退出码 2，任何步骤都不会启动
python3 -I checkpoint_runner.py run examples/python.json \
  --allow-python scale.py=8d89a78e42f73ffb84fdd082c22c6c95d56fd614c515ee0835a503754229c68f
cat examples/.checkpoint-python/stats.out
```

输出数量为 3，总和为 600。重复执行同一条已授权命令会跳过全部三步。在 `steps` 中按以下格式声明脚本步骤。

```json
{"id":"scaled","op":"python","script":"scale.py","args":["10"],"inputs":["@measure"]}
```

- 将自己审阅过的独立单文件脚本放入计划旁的 `scripts/`。文件名须匹配 `[a-z][a-z0-9_-]{0,63}\.py`，上限 256 KiB。禁止链接，不支持自选解释器、命令字符串、Shell 展开、自动下载或安装钩子。
- 每次使用 `run` 和 `resume`，每个不同的脚本都必须提供一次 `--allow-python 文件名.py=SHA256`，包括预计能复用结果的脚本。遗漏、多余、重复或错误的授权均在第一步之前被拒绝。授权针对本次调用中的脚本字节，无法保证参数安全。`dry-run` 会列出脚本名、摘要和参数，预演与状态检查只读取脚本，不执行。
- 执行器使用当前 Python 解释器和 `-I -S -B -X utf8` 运行已审阅字节的私有副本。`args` 最多 32 个 UTF-8 字面量字符串，每项最多 1,024 字节，不接受 NUL。关闭第三方包和本地模块搜索，仅主动传入 `LC_ALL=C`，运行时仍可能设置平台默认变量。进程列表、预演和历史会显示参数，切勿携带秘密。
- 每次尝试都会建立新的私有工作目录。0–16 个声明输入依次复制为 `input-0`、`input-1` 等。标准输入读取第一份副本，无输入时立即到达 EOF。需要文件名的脚本可以在 `args` 中接收 `"input-0"`。标准输出作为唯一结果，允许文本或二进制，标准错误会丢弃。退出码非零、超时或标准输出超过 8 MiB 均判失败，保留旧结果。单凭退出码无法定位脚本异常，请用合成输入单独调试已审阅的代码。
- 指纹包含脚本 SHA-256 和大小、带字面参数的规范化配置、声明输入及上游摘要、Python 实现及版本、执行器版本与协议版本。脚本变化后旧授权失效，参数变化后缓存失效。未声明的宿主机状态、时间与网络响应无法纳入缓存，请使用确定性脚本并声明全部数据依赖。历史只存脚本元数据，请自行留存源文件。

**中断与副作用。** 超时时间包括准备副本、启动和执行，清理可能额外耗时。短期监控进程持有目录锁的副本，通过管道判断执行器是否仍在运行。取消、超时或执行器意外终止后，它会尝试停止脚本进程组并回收组长。脚本成功后也会终止普通后代进程。请勿脱离进程组、启动服务或依赖后台工作。自行脱离的进程、监控进程同时被强杀或不可中断的系统调用，均可能导致清理不完整。崩溃可能遗留包含输入与代码副本的临时目录。工具不限制 CPU、内存、网络和脚本在宿主机上自行写入的其他文件。

执行按至少一次设计。脚本失败、超时或中断时，可能已经改变宿主机。除非重复执行安全，否则保持 `retries` 为 0。恢复前先核查外部影响。中断的脚本必须**同时提供本次脚本授权和 `--confirm ID`**，两项参数都不会撤销副作用。仅用内置操作的 1.0 历史可继续复用，添加脚本步骤前请备份，1.0 无法读取新增的脚本记录。


## 判断如何恢复

`validate` 只检查计划。`status`、`dry-run` 与 `history` 支持 `--json`，都不会写入状态。即使计划内容已经无效，仍可查看历史。预演时，依赖未来结果的步骤显示 `RECHECK`。`run` 与 `resume` 在某一步耗尽尝试次数后停止。

| 当前状态 | 接下来的操作 |
| --- | --- |
| `success` | 核对通过。再次运行不会改动该输出，也不追加尝试记录 |
| `pending` / `stale` | 从未运行或指纹已改变，执行 `run` 即可计算 |
| `blocked` | 先处理依赖，依赖就绪时重新判断 |
| `input_missing` | 指定的文件不存在，运行时按计划决定是否重试 |
| `failed` | 检查原因并修复，执行 `resume` 会重新获得一轮尝试次数 |
| `interrupted` | 主动取消或进程意外终止，可能已有输出。检查后执行 `resume 计划路径 --confirm ID` |
| `missing` / `modified` | 已记录的输出丢失或被改动。恢复原始内容，或用 `resume 计划路径 --confirm ID` 明确授权替换 |

有多项待确认时，逐个重复 `--confirm ID`。确认仅对当前调用有效，不会强制重跑校验通过的成功步骤。遇到没有运行记录的同名输出时，工具拒绝覆盖，请先移走。更新失败时旧输出可能仍在，使用前务必查看状态。

退出码 `0` 表示命令完成，状态报告中仍可能有异常步骤。`1` 表示尝试耗尽，`2` 表示计划、存储、完整性或确认问题，`3` 表示目录正忙，`130` 表示已处理 Ctrl-C 或 SIGTERM。强杀时由操作系统返回相应的信号退出状态。

## 记录与可靠性

`job.json` 对应专用目录 `.checkpoint-job/`。`ID.out` 保存最近一次发布的字节。`history.json` 记录尝试序号、UTC 时间、轮内次数、补全默认值的配置及字面量、输入大小及摘要、上游指纹及摘要、错误和成功输出信息。缺失输入的内容信息为 null。要精确复现，请自行留存原始输入和计划，工具不会归档旧版本输出或源文件。

步骤指纹包含操作版本、补全默认值的配置、实际输入内容摘要、上游步骤的指纹及输出摘要。修改重试次数也会让依赖项重新计算。如果修复后内容和指纹均相同，下游结果仍可复用。缓存只看各步骤最近一次尝试，从不依据文件修改时间判断是否跳过。

每条命令都对计划所在目录申请非阻塞的协作锁，读操作也一样。目录已被占用时立即退出。执行器先提交运行中标记，再原子替换输出，最后提交成功记录。每次替换使用同目录临时文件、文件同步、重命名和目录同步。重新取得锁后若发现遗留运行中标记，就按异常中断处理。以后补记的结束时间表示发现中断的时间。崩溃可能留下不会被读取的临时文件。

**按至少一次执行设计。** 写入输出和记录成功之间可能发生中断，恢复时可能重复执行。内置操作只发布本地文件。手动确认意味着允许替换相关输出，外部使用者引发的副作用需自行核对。工具不承诺恰好一次执行，也不保证机器断电时数据绝对安全。

## 适用范围与上限

- 只使用自己信任的私有本地计划目录及其上级路径。不支持恶意并发写入、网络共享盘或 Windows。工具拒绝受管路径中的符号链接、多硬链接文件和特殊文件。协作锁只约束遵循该锁的进程，无法隔离恶意操作。
- 计划文件名匹配 `[a-z0-9][a-z0-9_-]{0,63}\.json`，步骤 ID 匹配 `[a-z][a-z0-9_-]{0,39}`，普通输入名匹配 `[a-z0-9][a-z0-9._-]{0,99}`。不支持子目录、扫描或自选输出路径。执行前检查计划。输出可能包含输入原文，请勿将秘密写入计划或历史。
- 计划上限 64 KiB、64 步。每步输入合计与单个输出分别不超过 8 MiB。历史上限 1,000 次尝试或 8 MiB，并为当前结果预留空间。状态转换会重写整份记录，适合小批量任务。
- 校验和与结构检查可以发现意外损坏，不能验证写入者身份，也无法识别旧的有效副本。已有工作目录的记录丢失、损坏或已满时，请保留现场，从可信完整备份恢复，或归档整个目录后有意重新开始。移除整个目录或更改计划文件名会启动新任务。

## 测试

```sh
python3 -I -B -m unittest discover -s tests -v
```

测试在独立合成目录中启动实际 CLI，包含进程终止、记录损坏和并发锁竞争。[验收记录](VERIFICATION.md)列出本地证据和未验证边界。GitHub Actions 使用标准 Ubuntu runner 自带的 Python。
