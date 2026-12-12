# EOS 上联抖动与 BGP 会话中断回放

这是 T1 的合成 lab 案例。使用文档专用地址段和虚构的 EOS 输出。全部操作可离线运行；厂商消息格式的实机覆盖在真实 lab 接入阶段另行验证。

## 重放与测试

在项目的 Python 3.12 环境中安装 `agent/requirements.txt` 和 `agent/requirements-test.txt`。以下命令从仓库根目录运行。

```sh
cd agent
PYTHONPATH=. python tests/replay_eos_uplink.py --format syslog
PYTHONPATH=. python tests/replay_eos_uplink.py --variant baseline > /tmp/eos-uplink-bundle.json
python -m unittest discover -s tests -p 'test_eos_uplink_replay.py' -v
```

第一条输出五行换行分帧的 Syslog 文本；四条来自 leaf，一条来自 spine。第二条输出同一案例的原始接收记录、清单、按案例时钟生成的拓扑与 BGP 观测，以及经过临时配置库入库和固定版本比较得到的配置证据。重试回放请使用 JSON 包里的接收 ID；裸 Syslog 文本只携带设备发送的字段。工具不联网，也不向设备发送命令。

## 输入与预期

- `frames.ndjson` 包含原始报文、接收时间、发送方及接收 ID。`case.json` 给出合成的两端清单、独立采样时间、时钟误差、LLDP 表和 EOS RIB 输入。
- `leaf-bgp.txt` 是事前邻居摘要。`leaf-before.cfg` 和 `leaf-after.cfg` 是两次配置观察。回放使用项目的 BGP、LLDP、路由解析器、拓扑构建器、配置入库及版本比较函数。导出仅保留版本内容指纹与公开差异。
- `expected.json` 是测试侧答案。回放工具不读取该文件，后续模型请求也只应取回放包中的授权证据。
- 正例的 leaf Ethernet1 直连 spine Ethernet5，BLUE 中的邻居为 192.0.2.1。接口于 09:41:58 UTC 中断，邻居在 4 秒后中断；接口恢复 9 秒后才观察到邻居恢复。同期配置只有描述变化。

| 变体 | 验收重点 |
| --- | --- |
| baseline | 邻居、路由及 LLDP 指向同一端口对；时间线与恢复完整。 |
| reordered_retry | 重投携带同一接收 ID，输入乱序，仍归为一次故障、四个主状态转换。 |
| wrong_vrf | 相同地址的 BGP 日志来自 RED，路由和直连配置属于 BLUE。两种状态可单独观测，关联应待查。 |
| clock_overlap | 单条设备时间误差上界改为 3 秒，采用计划中的保守区间规则，4 秒间隔的先后未定。 |
| future_snapshot | 链路及路由观察晚于中断；事后端口对无法作为事前物理连接的证据。 |
| missing_bgp_up | 只收到接口恢复，BGP 恢复仍待观察。 |
| peer_removed | 保持接口描述不变，事后快照仅缺少 BLUE 目标邻居的显式 remote-as 行，差异应进入竞争解释，并引用前后版本。 |

## 后续事件详情与研判验收

离线测试直接检查证据。在 T4–T6 可提供事件详情和建议后，使用测试适配器将每个变体的实际查询响应投影成 `<variant>.json`，放入同一临时目录。适配器只映射字段及 ID，不重新计算判定。执行下列命令后，缺少导出、错误映射、遗漏恢复、非法引用均应使测试失败。未设置目录时，测试报告明确跳过这一项。

```sh
AIOPS_UPLINK_REPORT_DIR=/path/to/actual-reports python -m unittest discover -s tests -p 'test_eos_uplink_replay.py' -v
```

导出包含 `case_id`、`variant`、`incident_count`、`device_id`、`neighbor`、`vrf`、`local_port`、`remote_port`、`primary_timeline`（接收 ID、状态、UTC 时间的三元组列表），以及 `mapping/order/recovery/config_review` 四个判定。若事件拆分，时间线是该案例各独立观测的时间序列。报告以 `evidence_ids` 列出本案例的引用，`mapping_evidence_ids` 只列支持端口映射的证据。采用日志接收 ID、拓扑 link/route ID 和配置内容指纹，使测试断言独立于临时数据库的版本 UUID。`analysis` 含 `facts/next_checks/counterevidence`（每项含 text、evidence_ids）和 `missing_evidence`。此契约用于测试导出；真实模型标识、时延与专家人工复核由后续集成验收记录。

## 模型接入与分工

回放、设备身份绑定、VRF/路由到端口的映射、时间误差计算、配置差异、接口及 BGP 恢复判定由程序负责。规则给出事实、关联候选和证据缺口，网管可以直接复核。

本地 Qwen 的输入是单一事件的脱敏证据包。验收模型的三项输出：用中文解释为什么优先检查某条链路；遇到邻居配置删除等竞争解释时列出支持与反证；给出带设备、接口、时间窗和引用的排查顺序。证据不足时须说明缺少什么。服务端校验引用，网管复核建议；单案例可以用固定规则生成模板建议，模型是否节省排查时间要靠后续多案例对照。

联调时从实际部署 Agent/worker 的主机或容器验证内网 API 基础地址、服务协议、实际模型 ID、鉴权与证书要求，只登记密钥引用。先用合成短请求验证可达性、模型标识与 JSON 输出，再分别输入 baseline 和 wrong_vrf。保存调用时间、任务 ID、模型标识、证据摘要及响应；核对端侧服务记录。测试导出中 analysis 带 source（local_model）、model_id、job_id、hypotheses；hypotheses 的元素与 facts 使用相同的引用结构。导出字段的机器校验和真实端点连通性、建议语义的人工核验分别记录。
