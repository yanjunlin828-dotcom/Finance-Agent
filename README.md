# Finance-Agent / FinResearch Agent

当前源码快照：2026-12-03 隔离候选。包含蓝白研究工作台、问题树、证据核对、逐节点分析、有限补查和报告发布。这是源码同步，不代表所有真实模型题型已通过验收。旧版网页预览及脚本保留供参考。

## 启动当前工作台

在仓库根目录，用单独的 Python 3.11 环境安装依赖并启动：

```powershell
python -m pip install -r environment/requirements.lock.txt
python -B agent.py workbench --port 8767
```

按启动提示进入本机 `/research`，`/demo` 是固定演示。默认不启用真实模型调用。仓库不包含本机凭据、原始资料、运行归档、索引或模型缓存；真实取材需在本机另行配置有权限的数据源。

## 入口

- `agent.py`：命令行和工作台入口。
- `src/finresearch/`：拆题、取证、分析、写作和发布。
- `workbench/` 与 `docs/designs/context_pipeline/workflow-board/`：本机服务和页面。
- `configs/`、`protocols/`、`examples/`、`tests/`：配置、协议和示例、测试。
