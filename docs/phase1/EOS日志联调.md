# EOS 上联与 BGP 事件联调

本交付支持 lab 的 EOS IPv4 直连 eBGP 案例。接收路径为设备/可信中继 → Vector TCP Syslog → Loki → 独立 worker → 事件库。Agent 每次发布拓扑后后台保存 lab 投影，已有配置巡检成功时保存版本 ID 和观察时间。详情查询按故障时刻从本地证据库读取。设备配置、Nautobot 和既有采集调度沿用原入口。

## 启动与观察

1. 按仓库原方式准备项目配置、清单及 `.env`。勾选允许采集的 lab EOS，核实设备 UUID、主机名及发送地址。设置强随机的 `AIOPS_INCIDENT_TOKEN` 供有权查看整个 lab 的人员使用，通过内网 HTTPS 网关或本地隧道访问 Agent。
2. 设备直发时，接收端看到的源 IP 须与清单管理地址一致；可信中继的地址填入 `AIOPS_SYSLOG_RELAYS`（逗号分隔），中继需保留并验证设备主机名。在管理网边界限制允许发送的设备/中继 IP。默认 TCP 5514 仅绑定宿主机回环；现场接入按需将 `AIOPS_SYSLOG_BIND` 设置为管理口地址。当前接收换行分帧的 Syslog TCP，样例采用 RFC 5424 的带时区时间。Vector 仅保留本案例两类 EOS 消息，消息模板见部署配置。
3. 在仓库根目录执行下列命令。先等 Agent 至少发布一轮清单与拓扑，并确认常规配置备份/巡检成功，再开始现场验收。首次启用前没有历史快照的故障会显示缺证。

```sh
docker compose --env-file .env -f docker-compose.yml -f docker-compose.incidents.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.incidents.yml logs --tail=50 incident-worker incident-vector
```

4. 通过 `Authorization: Bearer <lab 访问令牌>` 调用 `GET /api/events`、`GET /api/incidents` 和 `GET /api/incidents/{id}`。前两者可传 `limit`（1–500）。一个 BGP Established → 非 Established 观测作为事件入口。详情给出四类主状态、独立对端证据、配置版本、采样时间及结构化 diff。相同接收 ID 重放幂等。缺乏端口证明时，时间线可展示并列观测；`mapping=unproven`。
5. `AIOPS_CLOCK_ERROR_MS` 是单条时间戳的不确定度上界。默认 3000 毫秒；仅在有校时依据时调小。缺少同期配置或基线不兼容会标出缺口。只有接口 up 时 BGP 仍待恢复。两个配置采样点相同仍可能遗漏采样间隔内的变化。

## 存储和运行边界

- 事件详情读取 BGP 中断前后各 90 秒内的状态日志；物理映射只读不晚于首次异常的最新快照，检查行级 TTL、同 VRF 最长前缀、唯一 connected 出接口及带 LLDP 的已确认端口对。配置比较分别取首个异常之前、最后一个相关状态之后各 15 分钟内的最近成功观察。配置暂缺时，再查详情可补入新观察。
- Loki、Vector 缓冲和事件 SQLite 使用独立持久卷。Loki 以**接收时间**索引，设备时间用于事故排序。worker 持久保存水位，每次重叠读取 120 秒；超长延迟到达的消息可在 worker 容器执行 `python -m aiops_agent.incidents.worker --backfill START END`，用带时区的 ISO 时间指定接收窗口，每次最多 24 小时；补读不改变常规水位。首次启动从约 5 分钟前开始。达到查询上限会细分窗口；同纳秒饱和会报错并保留水位。归属不明的记录留在 Loki 中，worker 记录跳过原因。事件库随正常快照归档清理超过 14 天的日志和拓扑。已分析事件的入口随分析留存。分析、证据快照与反馈保留 90 天。Loki 启用 14 天保留。隔离原始日志库端口，仅网管服务访问。
- 正例覆盖直连单端口同 VRF 场景，人工确认的物理根因、业务中断和所有厂商报文的解析覆盖率需单独验证。事件详情可从 Network Pulse 的“事件复核”进入。设备只读缓冲补抓和统一登录角色对接属于后续工作。

## 在事件详情页复核

启用事件组件后，在 Network Pulse 选择“事件复核”，或访问 `/incidents`。输入 lab 令牌后，可从近期 BGP 中断列表选择事件。复制当前页地址可保留事件 ID。令牌仅在当前页面内存中使用；刷新整个浏览器页面后需重新输入，页面内“刷新证据”会沿用当前令牌。

- **日志时间线**按设备时间（UTC）合并主状态和已确认端口的对端佐证。展开一行可核对实体、设备 UUID、接收时间和日志 ID。
- **故障时刻的拓扑**显示历史快照时间、直连路由、物理端口对和 LLDP 观测来源。跨 VRF 时展示其他 VRF 的路由供核对，只有已证实的端口对会显示连线。
- **配置差异**用有序文本 diff 标出增加和删除的配置行。展开事前/事后观察可查看采样时间、来源、版本和内容指纹。观察缺失时页面提示补证。

可在有仓库测试依赖的 Python 3.12 环境中启动本机合成对照，命令在仓库根目录执行：

```sh
cd agent
PYTHONPATH=. python tests/preview_incidents.py
```

在本机打开 `http://127.0.0.1:8766/incidents#leaf-102`（BLUE 正例）或 `http://127.0.0.1:8766/incidents#red-leaf-102`（RED 反例），预览令牌为 `lab-replay`。预览使用临时数据库和生产查询/渲染代码，两例共用接口、配置和拓扑输入；反例仅更换 BGP 观测的 VRF。它只监听本机回环地址，退出后清理临时数据。若本机已有 Playwright 和 Chromium，预览运行期间可从仓库根目录执行 `node agent/tests/check_incident_page.cjs`，自动核对两个案例的时间线、端口、配置差异及窄屏显示。可通过 `CHROME_BIN` 指定已有 Chrome 路径。

### 在页面生成和核对建议

在已设置模型参数的事件详情页点击“生成排查建议”。先看“建议核查顺序”，点击建议下方的日志时间、路由、端口对或配置观察按钮，可直接展开该条证据。BLUE 正例应同时核对两端端口和故障窗口，RED 反例应核对所引路由的 VRF。模型返回的假设需由网管结合原始观察判断。

生成时页面会携带当前证据版本。若新采样已改变该事件，页面提示刷新，再用新证据生成建议。从「分析历史」可重新打开一版建议。每版固定保存当时的日志、拓扑和脱敏配置差异。新证据到达后，旧版仍可查看原引用。模型未配置、繁忙或返回无效结果时，时间线、拓扑和配置仍可查看。

合成预览默认关闭模型。要从浏览器验收真实推理，先在预览进程环境中导出下述模型参数，然后在 `agent/` 运行 `PYTHONPATH=. python tests/preview_incidents.py --with-qwen`。在另一个终端从仓库根目录执行 `node agent/tests/check_incident_page.cjs --with-qwen`，脚本会实际调用两次分析，逐一点击返回的证据引用，并模拟一次模型服务失败。自定义预览端口时给浏览器脚本设置相同的 `PREVIEW_PORT`。

### 记录网管反馈

部署方可在 Agent 环境中设置 `AIOPS_INCIDENT_OPERATOR_TOKENS`，值为以网管账号为键、独立高强度令牌为值的 JSON 对象。网管将个人令牌输入同一个 lab 访问框。共享 lab 令牌可浏览历史和生成建议。反馈使用具名令牌，由服务端识别账号。

打开目标分析，选择「有用」或「无用」，填写理由并保存。同一网管对同一版本提交一次；原样重试返回原记录。提交其他版本时会独立保存。页面显示网管账号、反馈时间和理由。合成预览的 `lab-replay` 对应演示账号 `lab-demo`。为合成预览提供 `--state-dir` 可在本机重启后继续查看已有反馈。

`GET /api/incidents/{id}/analyses` 列出版本；`GET /api/incidents/{id}/analyses/{job_id}` 返回该版建议、历史证据和反馈；`POST /api/incidents/{id}/feedback` 接收 `job_id`、`verdict`（`helpful` 或 `not_helpful`）及 `reason`。同一网管尝试提交不同内容时返回 409。查询和反馈沿用当前 lab 设备可见范围，包含对历史证据中对端设备的权限检查。启动时自动创建分析和反馈表，事件库 schema 版本为 1。

## 本地 Qwen 设置

默认无需模型即可查询全部确定性结果，详情返回 `model_status=not_configured`。获得现场参数后，在 Agent 环境中设置 `AIOPS_QWEN_BASE_URL`（如内网服务的 /v1 基础地址）、`AIOPS_QWEN_MODEL`、可选 `AIOPS_QWEN_API_KEY`，重建 Agent 容器使环境生效。当前适配 Chat Completions 协议，服务端直连，禁用代理、重定向和云回退。该实验入口同步请求，最多一个并发，每次请求的网络超时为 60 秒。结构、引用或反证完整性校验失败时自动重试一次；两次无效则返回 502。网络超时后可从页面手动重试。请求 `POST /api/incidents/{id}/analyses` 获取建议。成功结果通过字段和引用校验后，与证据修订、模型 ID、提示词版本和耗时一起持久化。真实推理验收需记录正例和跨 VRF 反例的模型标识、耗时、证据及网工判定。

支持 JSON Schema 的 vLLM 实例可设置 `AIOPS_QWEN_OUTPUT_MODE=json_schema`。此模式下，平台从日志、故障时刻的路由、LLDP 和配置采样生成带证据 ID 的事实。Qwen 负责提出假设、反证、缺口和下一步核查建议。接口会校验每条引用是否属于本事件。网管仍需判断被引证据是否支持具体表述。其他 Chat Completions 服务可沿用默认值 `prompt`。

从可以访问模型的主机导出上述环境变量后，执行以下命令。脚本使用临时库，通过生产事件分析 API 分别提交 BLUE 正例和 RED 跨 VRF 反例，输出含模型 ID、耗时、建议原文及证据引用的 JSON，供网管复核。

```sh
cd agent
PYTHONPATH=. python tests/verify_qwen_cases.py > qwen-review.json
```

正例应能定位两端端口、提出可执行的只读检查，并保留物理根因的不确定性。反例应指出 BLUE 路由不能证明 RED 邻居经过该端口，并提示核对 RED 的出接口。两次配置采样只支持描述其间可观察到的差异。脚本退出成功仅表示接口和基本结构检查通过，仍需逐条阅读建议。

### 工作台双案例实测记录

2026-12-11，用合成 EOS 回放和真实模型 `local-chat` 从 Chromium 点击生成建议。以下任务 ID 标识该次响应。两个案例的全部引用均从页面打开，并核对了展开记录中的证据 ID。

| 事件 | 任务 ID | 网页实测结果 |
| --- | --- | --- |
| BLUE，`leaf-102` | `7d491a4d-6187-4977-b2eb-17fb43effe3d` | 可打开两端接口日志、LLDP、路由和配置。反证完整地说明仅观察到接口描述差异，采样间是否出现影响链路或 BGP 的变更仍待查。 |
| RED，`red-leaf-102` | `c2e636de-bceb-456c-8293-f8628cd8789d` | 模型指出 192.0.2.0/31 属于 BLUE，无法证明 RED 邻居经过 Ethernet1。引用可打开 BLUE 的直连路由。 |

另在模型关闭和模拟 HTTP 502 时验证了手工复核路径。此次测试覆盖浏览器、事件分析 API 和推理服务，用例不包含现场设备输入或网工签收。

### A08 固定负载性能复测

在 `agent/` 目录运行下面的命令。复用前述模型连接参数，安装测试依赖并为本次结果指定一个新文件。每完成一次 HTTP 请求就写入一条 JSONL，包含请求摘要、模型实际返回的 token 数、每次模型尝试的耗时、该版建议及引用。

```sh
PYTHONPATH=. python tests/benchmark_qwen.py --runs 20 --queue-metrics --output /tmp/a08-run-01.jsonl
```

脚本在临时事件库串行调用事件分析 API。为复现计划中的约 2k 输入负载，仅在测试进程中追加本例归档拓扑和脱敏配置差异，并将单次模型请求的输出上限设为 500 token。默认连续运行 20 个相同 BLUE 正例，最后单独运行一个 RED 缺证样例。计时覆盖完整 HTTP 分析请求，包括字段和引用校验、可能的一次重试以及结果入库。P50 和 P95 用成功请求按最近秩计算，同时单列失败数。

启用 `--queue-metrics` 需要能只读访问 vLLM 的 `/metrics`。脚本在样本间读取目标模型的排队计数及等待秒数，只有计数增量等于该样本的实际模型请求次数且等待秒数未回退时，才记录本次总排队时间。指标缺失或有额外请求时该字段为空。性能复测不触发正式预览的分析历史。达标判定仍需结合实测输入长度、缺证样例语义和网工反馈。

## 可复现验证

从 `agent/` 目录，在安装仓库运行及测试依赖的 Python 3.12 环境执行：

```sh
python -m unittest discover -s tests -p 'test_incident_pipeline.py' -v
PYTHONPATH=. python tests/live_eos_pipeline.py --vector /path/to/vector --loki /path/to/loki --variant baseline
PYTHONPATH=. python tests/live_eos_pipeline.py --vector /path/to/vector --loki /path/to/loki --variant wrong_vrf
```

后两条各自创建临时数据库和回环监听，运行实际 Vector 0.45.0 与 Loki 3.4.2。脚本发送五条合成设备报文、轮询生产 worker、通过 FastAPI 测试客户端查询生产路由并断言结果。结束后关闭进程并清理临时数据。正例映射到对端 Ethernet5；跨 VRF 反例无已证实端口。两次均使用隔离的合成配置观察和拓扑，本机不连接任何网络设备或模型。

停用时停止 incident-worker、incident-vector 和 incident-loki，用原 Compose 文件重建 Agent。保留三个命名卷即可保留试点数据。

## A05 邻居配置差异复核（2026-12-12）

[Mac 上的 A05 事件](http://127.0.0.1:8767/incidents#leaf-102) 使用独立的合成数据。回放令牌为 `lab-replay`。[原 BLUE 和 RED 对照页](http://127.0.0.1:8766/incidents#leaf-102) 保留各自的分析历史。

在配置差异卡片中展开 09:40 和 09:43 UTC 两次观察。接口描述相同，唯一差异位于 `router bgp 65100 / vrf BLUE` 下，后一次观察缺少 `neighbor 192.0.2.1 remote-as 65101`。平台按邻居地址和 VRF 匹配这条显式配置。快照无法给出操作时刻，也无法判断它与中断的因果关系。

在分析历史中打开 `81ecf4c9`。真实端侧模型 `local-chat` 在 21.35 秒内给出结果，把配置移除与链路异常列为两种可能，建议核对配置审计的提交时间、操作来源，再与 Ethernet1 和 BGP 的状态变化日志对时。平台生成配置快照判词并校验双引用，模型生成核查步骤。已用 Chrome 从归档建议打开两份对应快照。实际现场根因与值班网工签评仍待补证。[本次推理与配置差异](evidence/a05-peer-removed.json) · [原 BLUE、RED 回归输出](evidence/a05-regression.json)

从仓库根目录在配置好 Qwen 环境变量后可以重跑。命令在临时数据库中生成合成事件并打印真实结果。

```sh
cd agent
PYTHONPATH=. ../.venv/bin/python tests/verify_qwen_cases.py --variant peer_removed
```

需要独立复核页时，可从同一目录运行 `PYTHONPATH=. ../.venv/bin/python tests/preview_incidents.py --variant peer_removed --with-qwen --port 8767 --state-dir ../data/mac-review/a05-state`。该命令使用本地回环地址，并在指定目录下为 A05 单独保存证据和分析历史。
