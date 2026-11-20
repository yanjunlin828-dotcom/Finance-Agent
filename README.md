# Finance-Agent / FinResearch Agent

FinResearch Agent 使用结构化规划、证据登记、财务计算和有界补查，将模型的分析和写作整理成带原文引用的研究报告。当前入口为仓库根目录的 `agent.py`。

## 启动

在 Python 3.11 的独立项目环境中执行。环境依赖见 [environment.yml](environment/environment.yml) 和 [requirements.lock.txt](environment/requirements.lock.txt)。

```powershell
python -B agent.py --help
python -B agent.py profiles
python -B agent.py workbench --port 8767
```

工作台启动后，打开终端显示的本机地址。离线消息接口使用 `create`、`advance` 和 `submit`。真实模型需显式选择供应商并配置本次授权。

研究任务需要在本机准备 READY 来源登记、匹配的年报 PDF 和页快照。运行产物保存在 `storage/pipeline_runs/`。本机配置、研究资料、运行产物和独立 Python 环境在 Git 之外管理。

当前工作台由 `workbench/` 提供，页面位于 `docs/designs/context_pipeline/workflow-board/`。旧版脚本、网页和测试可配合其对应的 Git 提交使用。上一版本见 [f452b2f](https://github.com/yanjunlin828-dotcom/Finance-Agent/tree/f452b2f281b434e9e7320d61f3504a1967c84c05)。
