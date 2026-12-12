# EOS 上联与 BGP 事件联调

本交付支持 lab 的 EOS IPv4 直连 eBGP 案例。接收路径为设备/可信中继 → Vector TCP Syslog → Loki → 独立 worker → 事件库。Agent 每次发布拓扑后后台保存 lab 投影，已有配置巡检成功时保存版本 ID 和观察时间。详情查询按故障时刻从本地证据库读取。设备配置、Nautobot 和既有采集调度沿用原入口。

## 启动与观察

1. 按仓库原方式准备项目配置、清单及 `.env`。勾选允许采集的 lab EOS，核实设备 UUID、主机名及发送地址。设置强随机的 `AIOPS_INCIDENT_TOKEN` 供有权查看整个 lab 的网管使用，通过内网 HTTPS 网关或本地隧道访问 Agent。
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
- Loki、Vector 缓冲和事件 SQLite 使用独立持久卷。Loki 以**接收时间**索引，设备时间用于事故排序。worker 持久保存水位，每次重叠读取 120 秒；超长延迟到达的消息可在 worker 容器执行 `python -m aiops_agent.incidents.worker --backfill START END`，用带时区的 ISO 时间指定接收窗口，每次最多 24 小时；补读不改变常规水位。首次启动从约 5 分钟前开始。达到查询上限会细分窗口；同纳秒饱和会报错并保留水位。归属不明的记录留在 Loki 中，worker 记录跳过原因。事件库随正常快照归档清理超过 14 天的数据；Loki 启用 14 天保留。隔离原始日志库端口，仅网管服务访问。
- 正例覆盖直连单端口同 VRF 场景，人工确认的物理根因、业务中断和所有厂商报文的解析覆盖率需单独验证。事件详情可从 Network Pulse 的“事件复核”进入。设备只读缓冲补抓、复核结论留存和多用户角色属于后续工作。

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

## 本地 Qwen 设置

默认无需模型即可查询全部确定性结果，详情返回 `model_status=not_configured`。获得现场参数后，在 Agent 环境中设置 `AIOPS_QWEN_BASE_URL`（如内网服务的 /v1 基础地址）、`AIOPS_QWEN_MODEL`、可选 `AIOPS_QWEN_API_KEY`，重建 Agent 容器使环境生效。当前适配 Chat Completions 协议，服务端直连，禁用代理、重定向和云回退。该实验入口同步请求，最多一个并发，60 秒网络超时；失败可重试。请求 `POST /api/incidents/{id}/analyses` 获取建议。响应字段和引用校验后发布给调用方，暂不持久化模型分析历史。真实推理验收需记录正例和跨 VRF 反例的模型标识、耗时、证据及网工判定。

支持 JSON Schema 的 vLLM 实例可设置 `AIOPS_QWEN_OUTPUT_MODE=json_schema`。此模式下，平台从日志、故障时刻的路由、LLDP 和配置采样生成带证据 ID 的事实。Qwen 负责提出假设、反证、缺口和下一步核查建议。接口会校验每条引用是否属于本事件。网管仍需判断被引证据是否支持具体表述。其他 Chat Completions 服务可沿用默认值 `prompt`。

从可以访问模型的主机导出上述环境变量后，执行以下命令。脚本使用临时库，通过生产事件分析 API 分别提交 BLUE 正例和 RED 跨 VRF 反例，输出含模型 ID、耗时、建议原文及证据引用的 JSON，供网管复核。

```sh
cd agent
PYTHONPATH=. python tests/verify_qwen_cases.py > qwen-review.json
```

正例应能定位两端端口、提出可执行的只读检查，并保留物理根因的不确定性。反例应指出 BLUE 路由不能证明 RED 邻居经过该端口，并提示核对 RED 的出接口。两次配置采样只支持描述其间可观察到的差异。脚本退出成功仅表示接口和基本结构检查通过，仍需逐条阅读建议。

## 可复现验证

从 `agent/` 目录，在安装仓库运行及测试依赖的 Python 3.12 环境执行：

```sh
python -m unittest discover -s tests -p 'test_incident_pipeline.py' -v
PYTHONPATH=. python tests/live_eos_pipeline.py --vector /path/to/vector --loki /path/to/loki --variant baseline
PYTHONPATH=. python tests/live_eos_pipeline.py --vector /path/to/vector --loki /path/to/loki --variant wrong_vrf
```

后两条各自创建临时数据库和回环监听，运行实际 Vector 0.45.0 与 Loki 3.4.2。脚本发送五条合成设备报文、轮询生产 worker、通过 FastAPI 测试客户端查询生产路由并断言结果。结束后关闭进程并清理临时数据。正例映射到对端 Ethernet5；跨 VRF 反例无已证实端口。两次均使用隔离的合成配置观察和拓扑，本机不连接任何网络设备或模型。

停用时停止 incident-worker、incident-vector 和 incident-loki，用原 Compose 文件重建 Agent。保留三个命名卷即可保留试点数据。
