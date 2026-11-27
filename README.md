# RSI Agent

一个 Python 3.11+ 的 RSI Agent 原型，包含 Coding Executor 和可修改自身的 Meta-Agent。终端配色使用 Colorama。

在本目录打开 PowerShell，配置支持 Chat Completions 工具调用的模型。

```powershell
python -m pip install -r requirements.txt
$env:RSI_MODEL = '<model-name>'
$env:RSI_BASE_URL = '<provider-base-url>/v1'
$env:RSI_API_KEY = '<provider-api-key>'
```

`RSI_BASE_URL` 默认是 `https://api.openai.com/v1`。使用该地址时也可以用已有的 `OPENAI_API_KEY`。本地无鉴权端点可省略密钥。

启动 Docker Desktop 并使用 Linux 容器。用 `docker info --format '{{.OSType}}'` 确认引擎返回 `linux`。`run`、`run-batch`、`meta` 和 `verify` 第一次运行会构建本地镜像。首次构建需要能下载 Python 基础镜像和 Git 软件包。构建完成后容器以断网模式运行，Agent 使用容器内本地 HTTP 代理，模型请求通过宿主进程转发。真实 API 密钥留在宿主。

## 工作区仓库与运行

在项目根目录运行下面的命令。也可以在任意目录用 `rsi.py` 的绝对路径启动。

```powershell
python rsi.py tree
$targetFolder = 'C:\path\to\target-repo'
python rsi.py workspace add target-repo $targetFolder --description "用于修复实验的起始代码"
python rsi.py workspace list
python rsi.py run --version initial --workspace target-repo "修复这个仓库里的具体问题并运行相关测试"
```

`--version` 默认使用 `initial`。

注册名由字母、数字、点、下划线或连字符组成，大小写视为同名。注册时把文件快照及可选描述保存在 `workspace-repo/`。`workspace list --json` 可输出注册记录。Executor 必须按注册名启动，每次都从快照复制到 `workspace-runs/名称_round_轮次_executor_时间戳`。该副本可写挂载到每题独立的 Linux 容器，Agent 代码以只读方式交给容器。`run_command` 在容器里运行，宿主保留产物和 trace。Docker 启动或运行失败时该任务会报错。

工具输出过长时会保留首尾，并标出中间省略的字符数。读文件每次最多返回 200 行，结果会提示后续行数和接着读的位置。

```powershell
python rsi.py workspace edit target-repo --description "新的描述"
python rsi.py workspace edit target-repo --name target-v2 --description "可以同时修改"
python rsi.py workspace edit target-v2 --description=
python rsi.py workspace remove target-v2
```

更名后，后续 `--workspace` 和批次清单里的 `workspace` 要使用新名称。删除会移除仓库中的注册和快照，保留导入源文件、运行副本及 trace。

## 并行跑一批任务

写一个 UTF-8 的 `tasks.json`。每一项的 `workspace` 填已注册的名称，`prompt` 填提示词。启动前会检查整份清单的注册名称。同一个名称可供多项任务使用，每项会拿到独立副本。`id` 可省略，默认按清单顺序生成。

```json
[
  {"id":"issue-a","workspace":"target-repo","prompt":"修复 A 问题并运行相关测试。"},
  {"id":"issue-b","workspace":"target-repo","prompt":"修复 B 问题并运行相关测试。"}
]
```

```powershell
$batch = python .\rsi.py run-batch --version initial --tasks .\tasks.json --jobs 2
python .\rsi.py verify --batch $batch
python .\rsi.py meta --version initial --batch $batch --out round-1 "根据整批轨迹改进 Executor"
```

`--jobs` 是并行上限，默认 2，`--turns` 是每项的模型调用上限。每项保留独立 trace。终端实时显示任务 ID、轮次、模型输出摘要和工具调用与返回预览，进度写到 stderr，stdout 返回一个 `batch.json` 路径。索引按清单顺序记录任务、注册名（`workspace_name`）、运行副本路径（`workspace`）、状态、用量和 trace 路径。给产物评分时使用运行副本路径。某项失败会记录详情并返回非零退出码，同批其他任务继续运行。任务正常结束仅表示 Executor 返回了结果，修复是否通过需由评测判断。

批次启动后会在默认浏览器打开本机实时页面。导航栏为每项任务提供一个页面，页头显示 Docker 引擎、运行中的容器数和单容器资源上限，每题显示容器启动、运行、回收或失败状态。终端同时输出这些生命周期事件。批次结束后可打开 `batch.json` 同目录下的 `batch.html` 离线回看。只用命令行时传入 `--no-live`。

`verify --batch` 默认使用本地 WorkBuddy Code shortlist 的原版脚本。也可以用 `--verifiers` 指定包含 `<注册名>/tests/verifier.py` 的目录。每题在独立评分容器的临时副本中执行，评分器只读挂载。报告保存在批次旁的 `scores.json`，逐题输出保留在 `verify_时间戳/`。当前接入的是 Python 脚本评分器。

## Meta-Agent

```powershell
python rsi.py meta --version initial --out round-1 "根据这次执行记录改善 Executor 的验证行为"
python rsi.py run --version round-1 --workspace target-repo "在同样的任务上试跑候选 Executor"
```

Meta-Agent 会把 Executor、自己的实现和共享工具复制到候选目录，直接编辑其中的 `rsi_agents/`。它能改自己的提案逻辑，也能增添模块。生成候选时会检查 Python 语法，并保存 `proposal.diff`。

Meta 可在候选工作区用 `run_command` 做语法、导入和单元检查。系统提示词严禁它直接或间接启动 Executor 跑数据集或基准，包括通过脚本或评测工具启动。数据集运行由外部发起。

提供 `--batch` 时，Meta 会把对应版本的批次索引和其中的 Executor 轨迹复制到候选的 `inputs/executor-batch/`，包括批次中失败的运行。如果该批次已经通过 `verify` 评分，Meta 还会收到 `inputs/scores.json`。模型按需读取这些文件。省略 `--batch` 时，Meta 沿用所选版本最近一次正常结束的 Executor 轨迹。存在父代的提案 diff 和生成父代的 Meta 轨迹时，也会一起复制到 `inputs/`。即使没有历史证据，Meta 仍可从目标和源码开始提案。Meta 用独立容器编辑候选，宿主校验并保存下一代。

`meta --out` 接收新的版本名，生成后会在 `candidates/` 下记录父版本。切换执行器或继续演化时，传对应的 `--version` 即可。

两条命令均接受 `--turns`，默认每次最多调用模型 16 次。模型会收到当前系统、总预算、当前轮次和剩余调用数。每次请求模型之前，命令行会先显示当前轮次和总预算，例如「第 2 / 16 轮」。进度写入 stderr，最终摘要写入 stdout。

## 上下文与短期记忆

Executor 和 Meta 默认保留系统提示词、原始任务、滚动摘要和最近的原始交互。达到整条请求的普通压缩阈值时，合并旧摘要与较早的轮次，默认保留最近 4 轮。整条请求超过模型输入上限时，改为保留最近 1 轮，并把更早的轮次和旧摘要合并。一次模型回复中的工具调用和对应返回作为同一轮处理。每个批处理任务的短期记忆独立。

| 环境变量 | 默认值 | 用途 |
| --- | ---: | --- |
| `RSI_CONTEXT_WINDOW_TOKENS` | 84,096 | 按所用模型设置上下文预算 |
| `RSI_CONTEXT_OUTPUT_RESERVE` | 4,096 | 为模型输出预留的空间 |
| `RSI_CONTEXT_COMPACT_AT` | 可用输入的 80% | 触发摘要的估算输入 token |
| `RSI_CONTEXT_KEEP_TURNS` | 4 | 压缩后原样保留的最近完整轮次 |

输入预算等于窗口预算减去输出预留，默认上限为 80,000 token，普通压缩在 64,000 token 触发。token 数先按文本大小估算，再根据接口报告的输入用量向上校准。模型摘要请求计入 `--turns`，至少为下一次正常调用留一轮。超预算时，如果模型摘要不可用或压缩后仍然过大，使用本地摘录兜底。最近一轮本身很大时会缩短内容，保留工具调用和返回的对应关系。如果提示词、工具定义和最低必要历史仍放不下，运行会报出预算错误。JSONL 保留各轮原始事件，以及模型摘要和本地兜底的记录。批次索引会计入模型摘要的调用和用量。

## 运行轨迹

Executor 和 Meta 的每次运行都会在项目的 `traces/` 自动创建 JSONL，并在启动时打印文件路径。文件名格式为 `round_n_executor_时间戳.jsonl` 或 `round_n_meta_时间戳.jsonl`。`initial` 对应 `round_0`，Meta 轨迹按目标候选的轮次命名。日志逐条保存运行状态、用户输入、模型回复、工具调用与结果及用量。失败、中断或没有产出候选的运行也会留下已写入的记录。

终端按轮次显示模型和工具事件。工具返回预览显示前 100 字，JSONL 保存模型实际收到的结果。单次 `run` 和 `meta` 默认打开本机实时页面，侧栏随容器刷新目录树，可展开工作区、输入证据和输出目录。运行结束后，HTML 报告保存在同名 trace 旁。`--html output.html` 可以指定报告路径，`--no-live` 可以关闭实时页面，也可以回放已有轨迹。

```powershell
$trace = Get-ChildItem .\traces -Filter 'round_0_executor_*.jsonl' |
    Sort-Object Name -Descending | Select-Object -First 1
python rsi.py view $trace.FullName --html output.html
```

HTML 也按轮次排版。回放 JSONL 时，根据其中的模型回复显示实际轮次。

## 扩展接口

在 `rsi_agents/extensions.py` 的 `configure(context)` 返回一个 `Extensions` 对象。两个 Agent 都调用这个配置入口，可以通过 `context.role` 分别配置。未配置的扩展默认为空，原有命令可以直接使用。

| 扩展 | 接入方式 |
| --- | --- |
| Skill | `skills` 是名称到 `Skill(description, load)` 的映射。模型先看到目录，按需通过 `load_skill` 读取单项正文。 |
| 工具 | `tools` 接收 `(Python 函数, 工具定义)`，工具定义可用 `runtime.tool()` 构造。函数通过关键字参数接收输入，返回文本。 |
| 提示词与上下文 | `instructions` 追加系统提示。`prepare_messages(context, messages)` 在每次请求模型前可调整消息。 |
| 模型 | `model(messages, tools)` 可以覆盖默认模型调用，返回 `(assistant_message, usage)`。 |
| 记忆 | `read_memory(context)` 提供本轮相关经验。`remember(context, outcome)` 接收运行摘要，以及 Meta-Agent 的候选评估和拦截结果。 |
| 运行记录 | `on_event(context, event)` 观察本轮任务、模型回复、用量和工具结果，和 JSONL 轨迹使用同样的记录结构。 |
| 候选评估 | `evaluate_candidate(candidate)` 接收父版本和候选目录、改进目标、可选的单次轨迹或批次索引路径 `candidate.context.input_trace` / `input_batch` 及本轮检索出的记忆。返回的 JSON 字典随候选保存为 `evaluation.json`。 |
| 候选门槛 | `candidate_gate(candidate, evaluation)` 在候选保存前执行。返回 `None` 表示通过，返回理由文本会拦截候选。 |

接入一个 Markdown Skill 可以这样写。正文由模型在需要时加载。

```python
def configure(context: RunContext) -> Extensions:
    if context.role == "executor":
        skill_path = Path(r"C:\AgentSkills\review\SKILL.md")
        return Extensions(skills={
            "review": Skill(
                description="检查代码改动和相关测试覆盖",
                load=lambda: skill_path.read_text(encoding="utf-8"),
            ),
        })
    return Extensions()
```

Meta 会在正常结束时保存一份随候选版本演进的记忆。候选发布后可在该版本的 `meta-memory.json` 查阅。下一次选择该版本作为父代时，Meta 会自动加载这份记忆。每轮记忆也保存在对应 Meta trace 旁的 `.memory.json`，包括完成但没有源码改动的运行。

扩展可以通过 `--state-dir` 使用自定义持久状态。这个路径会进入 `RunContext`，存储格式由扩展决定。候选评估读取的是本轮运行的扩展，候选中的新配置会在候选启动下一轮时加载。

也可以在外部 Python 脚本中调用 `executor.execute(task, workspace)` 或 `meta_agent.propose(goal, output)`，通过 `extensions=Extensions(...)` 传入本轮配置。两种调用同样自动留存轨迹。候选生成、评估和选择可由外部脚本编排。

初始结构参考 [HyperAgents 的初始 Agent](https://arxiv.org/pdf/2603.19461v2#page=22)。
