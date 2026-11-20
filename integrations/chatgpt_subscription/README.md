# ChatGPT订阅可选入口

本目录是原金融Agent的外部响应生产者。原`agent.py`、`run_agent.ps1`、DeepSeek配置及`src`保持原样。订阅任务继续使用原来源、计算、证据接受、作者校验和发布机制。

从`finresearch_agent`目录运行，使用现有独立Python环境，不需要安装依赖：

```powershell
.\integrations\chatgpt_subscription\run.ps1 --help
.\integrations\chatgpt_subscription\run.ps1 doctor
.\integrations\chatgpt_subscription\run.ps1 schemas
```

`doctor`只读本地依赖和账号索引，不登录、不刷新、不生成。原入口继续按[原使用说明](../../30_新流程接口与目录使用说明.md)使用。

## 登录与模型目录

```powershell
.\integrations\chatgpt_subscription\run.ps1 login --account main
.\integrations\chatgpt_subscription\run.ps1 models --account main
```

登录打开官方浏览器授权页。请确认授权的应用为FinResearch Agent，并在ChatGPT Usage设置中检查该应用是否允许使用credits。当前系统不能替你保证远端账号额度，也不会自动购买credits或切换API。

凭据仅在当前Windows用户的`%LOCALAPPDATA%\FinResearchAgent\ChatGPT\`受保护存储，使用DPAPI和受限ACL；不读取Codex凭据或DeepSeek/API密钥。账号注册之间的令牌独立保存。不要把授权回调、令牌文件或刷新令牌复制到项目、聊天或报告。

模型目录按本次登录账号查询。目标为`gpt-6.1-terra`，不可见时停止，不自动更换模型。登录成功、模型可见与实际推理成功是三个不同结果。

可显式使用`configs/providers/chatgpt_subscription_sol.json`选择`gpt-6.1-sol`，采用该模型支持的`reasoning_effort=low`。原默认配置仍为Terra。Sol必须在本账号模型目录可见，不可见时停止；不将Terra的`none`推理设置复制给Sol。模型切换只用于新任务，不修改旧任务身份或恢复旧失败请求。Sol的支持范围见[官方模型说明](https://developers.openai.com/api/docs/models/gpt-6.1-sol)。

本机工作台为新订阅任务使用独立配置 `configs/providers/chatgpt_subscription_sol_62.json`，模型为 `gpt-6.2-sol`，推理强度为 `medium`。该模型须在本账号的模型目录可见。已有任务按创建时冻结的适配器版本与模型身份读取或恢复。[GPT-6.2 迁移说明](https://developers.openai.com/api/docs/guides/latest-model#migration-quickstart)

## 单次连通生成检查

为此准备`purpose=PROBE`、`maximum_calls=1`的独立有限策略后，可执行一次简单JSON问答。它消耗订阅额度，不能用登录授权本身代替生成授权：

```powershell
.\integrations\chatgpt_subscription\run.ps1 probe --run <新探测名> --account main --policy <本次探测策略JSON>
.\integrations\chatgpt_subscription\run.ps1 status --run <原探测名>
```

同一探测目录不会重复请求；结果不明时保留记录，不能删除目录或换名字自动补测。探测记录不是金融研究结果。

## 新任务及逐步执行

每个任务需要一份显式订阅策略JSON。字段及类型可用schemas命令查看，核心字段为：

- `execution_mode`：真实订阅为`CHATGPT_SUBSCRIPTION_LIVE`，离线测试为`SUBSCRIPTION_FIXTURE`，创建后不可转换。
- `purpose`：完整研究为`RESEARCH`；一次连通测试为`PROBE`。
- `authorization_reference`：用户本次有限授权的引用，不得复制旧任务授权冒充新授权。
- `account_registration_sha256`：models命令返回的账号注册指纹。
- `scope_sha256`：研究问题中`explicit_scope`按本接入的canonical JSON摘要计算；PROBE使用provider模块公布的PROBE_SCOPE。
- `maximum_calls`、`maximum_elapsed_seconds`、`maximum_response_utf8_bytes`：本次有限范围，不超原研究包络；研究至少保留一次作者机会。
- `credits_permission`：`USER_MANAGED_UNKNOWN`，或用户实际确认后填写`USER_CONFIRMED_PLAN_ONLY`。此声明不是服务端额度查询结果。

由可信控制器准备好问题、原研究包络和策略后运行：

```powershell
.\integrations\chatgpt_subscription\run.ps1 create --run <新任务名> --request <问题JSON> --envelope <原包络JSON> --config configs/providers/chatgpt_subscription.json --account main --policy <本次策略JSON>
.\integrations\chatgpt_subscription\run.ps1 preflight --run <新任务名>
.\integrations\chatgpt_subscription\run.ps1 advance --run <新任务名>
.\integrations\chatgpt_subscription\run.ps1 status --run <新任务名>
```

以上尖括号是占位符。create不生成答案；advance最多发送一次。run命令可在同一有限策略内连续advance，遇到可信标准审阅、澄清、首错、UNKNOWN或资源停止立即返回。

`review-templates`、`requirements`和`reply`转交原公开接口，分别接收原格式JSON；requirements额外需要`--company`，reply可显式带`--research`。必须使用实际自然规划的问项身份和经过审阅的标准，接入器不会自行填入答案或批准标准。

## 结果与恢复

研究产物仍在`storage/pipeline_runs/<新任务名>/`。该任务的`subscription/`保存独立发送账本、请求体、完整回执及不完整输出。`storage/subscription_initializations/`只保存订阅任务初始化身份，不含凭据。

完整回执保存后发生中断，再次advance会按同一request_id恢复提交，不重新请求模型。没有可靠终态的发送标为UNKNOWN，保留已占机会并停止；不能删除账本重新运行。初始化中断可使用recover-init，但身份或权威记录不全时拒绝重置。

recover-init使用原创建意图处理“核心目录尚未建立”和“核心任务已建但接入器尚未初始化”两种情况，沿用原请求默认值、创建时间和额度；原核心或适配器版本改变时拒绝恢复。绑定JSON导出丢失时，仅从匹配的原SQLite权威记录重建，不重建数据库、不清空已有调用或回执；权威记录损坏仍拒绝恢复。

```powershell
.\integrations\chatgpt_subscription\run.ps1 cancel --run <新任务名>
.\integrations\chatgpt_subscription\run.ps1 recover-init --run <原初始化任务名>
.\integrations\chatgpt_subscription\run.ps1 logout --account main
```

取消不抹掉已发送调用；退出会报告远端撤销是否确认。切回DeepSeek只需使用原入口创建新任务，不能在同一任务中更换供应商或账号。

## 必须了解的资源边界

订阅接口当前不支持`max_output_tokens`。本地限制请求数、时限、接收字节和下一次发送，不等于服务端输出token硬上限或远端额度预留。停止本地等待不能证明远端已停止计算。

正文限额与SSE协议流分别计量。正文沿用任务包络，公开配置另设总流128,000,000字节、单事件4,000,000字节和300,000个事件，预检同时展示；协议字段及终态快照不占正文额度。越界仍停止，正文必须有完整completed及一致usage才可提交。上述数值是本地资源保护，不是服务端token或美元硬限。修改适配器或配置后须建新任务，旧UNKNOWN不重发。

状态中的subscription部分统计外部发送机会和已知真实usage。美元金额未知时为null；原engine中的paid_calls=0是原离线交换含义，不代表没有订阅消耗。失败和UNKNOWN也不算免费重试机会。

使用原角色工作集，不附加开发对话、全量历史或其他任务资料。完整Responses终态只表示模型请求结束，金融事实、实际证据采用和文章是否合格仍由原C4/C5/C6判断。

设计依据见[接入方案](../../docs/designs/model_access/ChatGPT订阅可选接入实施方案_20261102.md)。统一进度见[01第17节](../../01_分阶段实施路线与验收计划.md)。当前官方限制见[OpenAI文档](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)。
