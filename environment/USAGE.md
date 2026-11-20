# 当前独立环境的使用

Python3.11单独管理，当前基线为3.11.16。`finresearch_agent/run_agent.ps1`优先选择正式项目根目录的`.runtime/baseline/Scripts/python.exe`，备用为`.runtime/baseline/python.exe`，不改变全局Python版本，不修改全局PATH。环境定义在本目录，实际解释器在上一层正式项目的`.runtime`中。

- `requirements.lock.txt`固定现有包版本，仍是当前来源输入锁的一部分，未修改。
- `environment.yml`保留现有环境创建定义，未安装或升级任何依赖。
- 旧S0环境说明原字节归档到`../archive/legacy_20261024/environment/README.md`，其中旧探针命令不再作为当前入口。

在`finresearch_agent`目录执行（从正式项目根目录先`cd finresearch_agent`）：

```powershell
.\run_agent.ps1 --help
.\run_agent.ps1 demo --run my-offline-demo --incremental
```

工程演示使用本地资料与合成离线响应，不调用收费模型，不认证真实AI研究质量。新接口、输出和目录说明见`../30_新流程接口与目录使用说明.md`。首次创建环境或安装依赖仍需按项目授权要求执行，不因本说明自动授权联网安装。
