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
- 正例覆盖直连单端口同 VRF 场景，人工确认的物理根因、业务中断和所有厂商报文的解析覆盖率需单独验证。当前入口为 API。设备只读缓冲补抓、人工复核页面和多用户角色属于后续工作。

## 本地 Qwen 设置

默认无需模型即可查询全部确定性结果，详情返回 `model_status=not_configured`。获得现场参数后，在 Agent 环境中设置 `AIOPS_QWEN_BASE_URL`（如内网服务的 /v1 基础地址）、`AIOPS_QWEN_MODEL`、可选 `AIOPS_QWEN_API_KEY`，重建 Agent 容器使环境生效。当前适配 Chat Completions 协议，服务端直连，禁用代理、重定向和云回退。该实验入口同步请求，最多一个并发，60 秒网络超时；失败可重试。请求 `POST /api/incidents/{id}/analyses` 获取建议。响应字段和引用校验后发布给调用方，暂不持久化模型分析历史。真实推理验收需记录正例和跨 VRF 反例的模型标识、耗时、证据及网工判定。

## 可复现验证

从 `agent/` 目录，在安装仓库运行及测试依赖的 Python 3.12 环境执行：

```sh
python -m unittest discover -s tests -p 'test_incident_pipeline.py' -v
PYTHONPATH=. python tests/live_eos_pipeline.py --vector /path/to/vector --loki /path/to/loki --variant baseline
PYTHONPATH=. python tests/live_eos_pipeline.py --vector /path/to/vector --loki /path/to/loki --variant wrong_vrf
```

后两条各自创建临时数据库和回环监听，运行实际 Vector 0.45.0 与 Loki 3.4.2。脚本发送五条合成设备报文、轮询生产 worker、通过 FastAPI 测试客户端查询生产路由并断言结果。结束后关闭进程并清理临时数据。正例映射到对端 Ethernet5；跨 VRF 反例无已证实端口。两次均使用隔离的合成配置观察和拓扑，本机不连接任何网络设备或模型。

停用时停止 incident-worker、incident-vector 和 incident-loki，用原 Compose 文件重建 Agent。保留三个命名卷即可保留试点数据。
