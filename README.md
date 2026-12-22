# agent-gate 本地报告台

零第三方依赖的静态页面和 Python 标准库服务。服务只绑定 `127.0.0.1`，并锁定启动时指定的工作区。原始配置、用例、轨迹、报告和基线只读；导入文件和重跑产物写入隔离目录，不覆盖原文件。

需要 Python 3.10 或更新版本。以下命令以 Windows PowerShell 为例，在本项目根目录执行。加上 `--open` 会在服务就绪后打开浏览器；不加时可手动访问 `http://127.0.0.1:8765/`。

## 启动方式

### 1. 指定工作区并启用 Audit / Diff

先设置 `agent-gate.pyz` 的本机路径。路径只保存在当前 PowerShell 会话中，不需要写进项目文件：

```powershell
$AgentGatePyz = Read-Host "agent-gate.pyz 的本机路径"
py -3.12 .\server.py --workspace ".\demo-workspace" --agent-gate "$AgentGatePyz" --open
```

服务只允许浏览工作区中的文件。手动点击 Audit 或 Diff 后，新产物写入 `demo-workspace/.ui-runs/<run-id>/`。页面的“导入 / 拖拽文件”支持一次导入多个 `.json` 或 `.jsonl` 文件，报告会同时出现在当前报告和基线列表中。

如果只想浏览，省略 `--agent-gate` 即可：

```powershell
py -3.12 .\server.py --workspace ".\demo-workspace" --open
```

页面会提示“未配置 `--agent-gate`，当前仅支持浏览”，并禁用重跑按钮。

### 2. 命令行直传文件

可将报告、基线、轨迹、配置和用例作为单独文件传入，不暴露其所在目录。未指定 `--workspace` 时，服务默认使用独立临时输出目录；也可以用 `--runs-dir` 指定隔离输出位置。

```powershell
$AgentGatePyz = Read-Host "agent-gate.pyz 的本机路径"
py -3.12 .\server.py `
  --agent-gate "$AgentGatePyz" `
  --report ".\demo-workspace\reports\current-audit.json" `
  --baseline ".\demo-workspace\baselines\previous.json" `
  --trace ".\demo-workspace\traces\demo.jsonl" `
  --config ".\demo-workspace\configs\demo.json" `
  --cases ".\demo-workspace\cases\demo.jsonl" `
  --runs-dir "$env:TEMP\agent-gate-ui-runs" `
  --open
```

所有命令行文件会作为只读文件登记，页面打开后自动选择已传入的报告、基线和轨迹。`--runs-dir` 仅能在未指定 `--workspace` 时使用。如果省略 `--agent-gate`，直传文件仍可浏览，但 Audit / Diff 不可运行。

## 合成演示数据

`demo-workspace` 包含用于本地界面验证的合成报告、基线、轨迹、配置和用例，覆盖阻断失败、多断言、基线退化、已恢复、诊断告警、无基线及历史轨迹提示。演示数据不是生产数据。

## 自动化验证

```powershell
node --check .\static\app.js
py -3.12 -m unittest discover -s tests -v
```

测试覆盖本地绑定、API 与静态页面、路径穿越和链接拒绝、原始文件只读、隔离产物、退出码 1、超时与错误恢复、命令行直传白名单以及文件导入分类和拒绝规则。CLI 子进程测试使用确定性替身；这些测试不替代与真实 `agent-gate.pyz` 的手动联调。

## 浏览器人工核对

- 正常态：确认命令行默认文件或工作区报告已选中，检查门禁和诊断状态、断言内容与排序。
- 纯浏览：确认未配置 `--agent-gate` 的提示出现，Audit / Diff 按钮禁用。
- 导入：拖入或点选多份文件，确认导入提示、下拉选项和报告详情更新；两份报告可分别选作当前报告和基线。
- 加载态：点击重跑，确认 Audit / Diff 按钮在执行中禁用，完成后恢复。
- 无基线：清空基线，确认页面显示“暂无基线 Diff”。
- 报错重试：选择无效配置或不可用的 `.pyz`，确认错误可见且可重试。
- 检查宽屏与窄屏布局、选中断言的联动高亮，以及浏览器 Console 无错误。
