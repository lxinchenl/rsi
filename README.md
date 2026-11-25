# RSI Agent

一个最小的 Python 3.11+ 起点，包含 Coding Executor 和可修改自身的 Meta-Agent。只用标准库。

在本目录打开 PowerShell，配置支持 Chat Completions 工具调用的模型。

```powershell
$env:RSI_MODEL = '<model-name>'
$env:RSI_BASE_URL = '<provider-base-url>/v1'
$env:RSI_API_KEY = '<provider-api-key>'
```

`RSI_BASE_URL` 默认是 `https://api.openai.com/v1`。使用该地址时也可以用已有的 `OPENAI_API_KEY`。本地无鉴权端点可省略密钥。

## Executor

```powershell
$targetRepo = 'C:\path\to\target-repo'
python -m rsi_agents.executor --workspace $targetRepo --trace run.jsonl "修复这个仓库里的具体问题并运行相关测试"
```

Executor 在指定工作目录里读文件、编辑代码、运行命令。命令进程使用本机权限。`--trace` 可省略，指定时应使用一个新文件。

## Meta-Agent

```powershell
python -m rsi_agents.meta_agent --feedback run.jsonl --out candidates/round-1 "根据这次执行记录改善 Executor 的验证行为"
```

Meta-Agent 会把 Executor、自己的实现和共享工具复制到候选目录，直接编辑候选代码。它能改自己的提案逻辑，也能增添模块。`--feedback` 可省略，也可以传入文本评估结果。候选目录中有完整可运行的代码和 `proposal.diff`。生成时会检查 Python 语法。

审阅候选后，从候选目录运行其中的 Executor 或 Meta-Agent。下面的 Meta-Agent 命令使用上一轮的候选代码作为起点。

```powershell
Set-Location candidates/round-1
python -m rsi_agents.executor --workspace $targetRepo "在同样的任务上试跑候选 Executor"
python -m rsi_agents.meta_agent --out ../round-2 "检查并改进 Meta-Agent 自己的提案逻辑"
```

两条命令均接受 `--turns`，默认每次最多 16 轮模型调用。

初始结构参考 [HyperAgents 的初始 Agent](https://arxiv.org/pdf/2603.19461v2#page=22)。
