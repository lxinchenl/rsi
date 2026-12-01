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

模型 API 响应中途断开、连接重置或超时后，宿主会按 1、2、4 秒的间隔重发同一个请求，最多额外尝试 3 次。重试事件写入 trace，Agent 轮次按逻辑请求计数。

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

已有题目引用的 workspace 会列出引用者，并阻止更名或删除。可先用 `task edit` 重新绑定。历史运行副本和 trace 单独保留。

## 题库与批次

题库位于 `task-repo/tasks.json`。每道题有唯一题名、题面、一个已注册的 workspace 和一个已注册的 verifier。多道题可以共用 workspace，并分别使用自己的评分规则。

```powershell
python rsi.py verifier add policy-score .\verifier.py
python rsi.py task add issue-a --workspace target-repo --verifier policy-score --prompt "修复 A 并运行相关测试"
python rsi.py task add issue-b --workspace target-repo --verifier policy-score --prompt-file .\issue-b.md
python rsi.py task edit issue-a --prompt "修复 A，包括空输入"
python rsi.py task list --json
python rsi.py run --version initial --task issue-a
```

`task edit` 可用 `--workspace`、`--verifier` 换绑，用 `--name` 更名。题面可用 `--prompt` 直接传入，也可用 `--prompt-file` 读取 UTF-8 文件。

```powershell
$batch = python .\rsi.py run-batch --version initial --tasks issue-a issue-b --jobs 2
python .\rsi.py verify --batch $batch
python .\rsi.py meta --version initial --batch $batch --out round-1 "根据整批轨迹改进 Executor"
```

也可以用 `--tasks-file .\tasks.json` 传入 UTF-8 题名数组，例如 `["issue-a", "issue-b"]`。批次按给定顺序解析整组题名，拒绝未知题名和重复项。每题使用独立的 workspace 副本。新批次会保存当时的题面、workspace 名、verifier 名称、修订号、启动命令和脚本快照；之后改题或更新 verifier 只影响新批次。

`--jobs` 是并行上限，默认 2，`--turns` 是每项的模型调用上限。每项保留独立 trace。终端实时显示任务 ID、轮次、模型输出摘要和工具调用与返回预览，进度写到 stderr，stdout 返回一个 `batch.json` 路径。索引按清单顺序记录任务、注册名（`workspace_name`）、运行副本路径（`workspace`）、状态、用量和 trace 路径。给产物评分时使用运行副本路径。某项失败会记录详情并返回非零退出码，同批其他任务继续运行。任务正常结束仅表示 Executor 返回了结果，修复是否通过需由评测判断。

批次启动后会在默认浏览器打开本机实时页面。导航栏为每项任务提供一个页面，侧栏显示选中任务的容器目录树。页头显示 Docker 引擎、运行中的容器数和单容器资源上限，每题显示容器启动、运行、回收或失败状态。终端同时输出这些生命周期事件。批次结束后可打开 `batch.json` 同目录下的 `batch.html` 离线查看运行记录和各任务最后的目录快照。只用命令行时传入 `--no-live`。

## 管理验证器

```powershell
python .\rsi.py verifier add policy-score .\verifier.py --description "检查规则合规性"
python .\rsi.py verifier list
python .\rsi.py task edit issue-a --verifier policy-score
python .\rsi.py verifier update policy-score .\verifier.py
python .\rsi.py verify --batch $batch
```

注册时会快照文件或目录。可以用 `verifier update` 替换源文件、改启动命令或只更新描述。工作区和验证器的 `list` 命令都显示引用它们的题名，并支持 `--json`。

一个验证器接收完整运行目录的路径。RSI 把临时副本挂载到 `/workspace`，并把这个路径作为命令的最后一个参数。验证器包只读挂载到 `/verifier`。在当前目录写 `score.json`，也可以写到环境变量 `SCORE_PATH` 指定的位置。输出需要包含有限的数值 `score`。其他 JSON 字段均为可选，会作为逐题 `details` 进入批次报告。

```json
{"score": 0.84, "metrics": {"correctness": 0.9, "coverage": 0.78}, "description": "边界条件待补充"}
```

`.py`、`.sh` 文件以及包含 `verifier.py` 的目录可以直接注册。其他入口用 `--command` 指定，放在命令最后。命令须能在评分容器里运行。

```powershell
python .\rsi.py verifier add bundle-check .\verifier-folder --command sh /verifier/check.sh
```

新批次从同目录的 `verifiers/` 读取评分脚本，重评仍使用同一修订。逐题评分和日志位于批次下的 `verify_时间戳/`，汇总保存在批次旁的 `scores.json`。历史批次继续使用原来的验证器查找逻辑，`--verifiers` 可以为旧格式批次指定 WorkBuddy 脚本目录。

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

Docker 下的 `rsi.py meta` 使用项目根目录的 `meta-notes.md`。它按实验完成顺序记录所有分支。`--version` 选择本轮父代，笔记则继承最近一次已保存的版本。优化阶段按需读 `inputs/meta-notes.md`。候选固定后，宿主在同一对话追加笔记维护请求，提供独立的 5 次模型调用预算和仅能写笔记的工具。

笔记依次包含 `initial`、每次优化的「父代 -> 候选」和末尾的 `Summary`。程序会验证旧条目及运行标记仍然齐全，然后原子保存。维护失败时，用优化总结补记本轮。旧 `meta-memory.json` 和 `.memory.json` 会在首次创建笔记时迁入。

扩展可以通过 `--state-dir` 使用自定义持久状态。这个路径会进入 `RunContext`，存储格式由扩展决定。候选评估读取的是本轮运行的扩展，候选中的新配置会在候选启动下一轮时加载。

也可以在外部 Python 脚本中调用 `executor.execute(task, workspace)` 或 `meta_agent.propose(goal, output)`，通过 `extensions=Extensions(...)` 传入本轮配置。两种调用同样自动留存轨迹。候选生成、评估和选择可由外部脚本编排。

初始结构参考 [HyperAgents 的初始 Agent](https://arxiv.org/pdf/2603.19461v2#page=22)。
