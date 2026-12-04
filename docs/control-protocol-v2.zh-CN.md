# 控制协议 v2

当前协议组合为 QUIC ALPN `rd-control/2`、Datagram 格式 v2 和注册修订 `direct-control/6`。三端须配套升级。

## 连接与可靠消息

TLS QUIC 的 ALPN 固定为 `rd-control/2`；完成握手后才处理业务消息，不接受 0-RTT 业务数据。证书与主机名验证由客户端配置完成。连接建立只代表传输就绪；应用还需按角色和会话认证注册。

每个 RPC 请求使用一个双向 stream，响应从同一 stream 返回。消息编码为 `uint32 big-endian body_length` + UTF-8 JSON，且必须接收到 FIN 才处理。JSON 对象包含 `v: 2`，拒绝重复键、非有限数、错误字段组合和超限消息。

- 请求：`{"v":2,"type":"request","method":"register","params":{...}}`。
- 成功响应：`{"v":2,"type":"response","result":{...}}`。
- 失败响应：`{"v":2,"type":"response","error":"access_denied"}`；错误码不携带令牌或原始负载。
- 单向事件：`{"v":2,"type":"event","method":"control_route","params":{...}}`，使用 unidirectional stream。

默认 RPC 上限 16 KiB、32 个并发请求/接收任务、5 秒组帧/处理超时。请求超时取消对应远端处理；stream ID 不复用，晚到响应不能完成新请求。连接关闭时取消并等待所属处理任务。传输层还限制等待 QUIC 确认的流数量，拥塞时拒绝继续排队。关键撤销通知遇到背压时，上层必须关闭目标连接并依赖车端 watchdog，不能无界重试。

## Datagram 固定格式

全部整数使用网络字节序。头部为 34 字节：

| 字段 | 字节数 | 含义 |
| --- | ---: | --- |
| magic | 2 | ASCII `RD` |
| version | 1 | 2 |
| kind | 1 | 下表消息类型 |
| session | 2 | 车辆控制会话编号，不能代替身份认证 |
| epoch | 16 | 服务端分配的非零 UUID。车辆状态请求和响应使用连接的状态流 UUID，其余当前消息使用配对代次 UUID |
| seq | 4 | 当前代次内的 uint32 序号，严格判断更新与回绕 |
| source_time_ms | 8 | 原始采样时间，Unix 毫秒。车辆反馈请求填 0，响应携带原始时间供诊断 |

| kind | 负载 | 语义 |
| --- | --- | --- |
| 1 CONTROL | 三个 float32 后接 16 字节窗口标记 | throttle/steering ∈ [-1,1]，brake ∈ [0,1] |
| 5 WINDOW | 16 字节随机标记 | 车端在当前配对代次内滚动签发；头部 seq 为窗口序号，source_time_ms 为 0 |
| 2 EXECUTION | uint8 status、uint64 completed_at_ms | 执行结果；status=1 表示设备 API 完成，2 拒绝、3 控制器未启用、4 已失效；不是实测车速/停车 |
| 3 TELEMETRY | float32 linear_mps、angular_radps | 来自传感器的真实测量；未接入传感器时不发送伪造值 |
| 4 STOP_STATUS | uint8 requested、confirmed | 两字段只允许 0/1；请求与物理确认分开，没有真实反馈时 confirmed=0 |
| 6 VEHICLE_STATUS | uint8 有效位掩码、四个 float32、四个 uint8 | 旧版直接推送的底盘状态。保留原编码，`direct-control/6` 中继跳过此类型 |
| 7 VEHICLE_STATUS_REQUEST | 16 字节非零请求 ID | 驾驶端请求底盘状态，`source_time_ms` 为 0 |
| 8 VEHICLE_STATUS_REPLY | 16 字节请求 ID、uint16 `sample_age_ms`、21 字节底盘状态 | 车辆端回显请求 ID，年龄为准备发送时的原始采样年龄，范围 0–10000 毫秒 |

两种底盘状态负载采用相同的字段布局。有效位掩码 bit 0..7 依次对应车速、转向角、左右轮速、档位、自动驾驶使能、驾驶模式和刹车状态。未置位表示字段未知，线上占位值必须为 0，解码后为 `None`。已置位的两个布尔字段只允许 0/1。档位和模式保留底盘原始 uint8 编码，转向角单位为 °。旧 `TELEMETRY` 继续表示线速度和角速度。

速度字段名为 `speed_mps`、`left_wheel_mps` 和 `right_wheel_mps`，单位固定为 m/s。`vehicle-status/2` 修正了旧 `vehicle-status/1` 的 km/h 约定；虽然 Datagram 长度和字段顺序相同，两种语义不能混用，注册时严格校验修订。

解码时校验固定长度、版本、类型、代次与数值范围。控制 Datagram 无送达保证。拥塞期间仅保留最新控制值，同代次的控制窗口和执行回执各保留最新一条。车辆反馈请求和响应均在队列空闲时尽力发送。注册、代次变更和停止请求使用可靠流。

## 新鲜度与代次约束

车端在本机单调时钟上记录每个标记的截止时刻。窗口长度取中继的 max_control_age_ms 与车端 command_timeout_ms 的较小值。驾驶端只可选择在该次 USB 采样之前已收到的标记。多个窗口可以重叠，丢失一次签发后可用后续窗口恢复。中继按收到标记的本机时刻检查转发资格，车端以自己的原始截止时刻检查执行资格。

执行线程和 watchdog 共用窗口的原始截止时刻。ACK 按配对代次、序号和原始采样标识匹配，驾驶端还用本机采样至确认的耗时检查 ACK 新鲜度。控制路径无需跨机比较 Unix 时间。独立遥测和停车状态仍按原时间戳检查，max_clock_skew_ms 保留用于观测数据。

采样和传送所用的时间会扣减车端 watchdog 的剩余预算。每次连接换代都丢弃旧代次命令、执行回执和待发数据。执行回执用于确认设备接口调用；车辆是否运动或停下仍需真实反馈。

## 已实现的中继业务

三端与共享包须匹配注册修订 `direct-control/6`。使用 `direct-control/5` 或更旧修订注册会收到 `protocol_upgrade_required`。

注册 RPC 为 `register(token, role, session, revision)`。令牌确定身份，申报的角色必须与服务端配置相符。只有 driving/vehicle 角色可注册对应 session。车端绑定独占，冲突连接不能覆盖已有绑定，同一连接不能二次注册切换身份。注册响应包含连接专用的 `status_stream` 和中继的 `idle_timeout_s`。已注册客户端以双方配置中较短空闲超时的三分之一为间隔调用 `clock({})` 保活。

工作台注册后，驾驶端默认每秒发送 10 个 `VEHICLE_STATUS_REQUEST`。中继确认请求来自已认证的驾驶连接，响应来自同一会话的已认证车辆连接。转发时，中继写入目标连接的状态流 UUID 和独立序号。一个已转发请求可匹配一次响应，任一端断开都会清除未匹配的请求。车辆状态流独立于行驶控制的启停和控制代次。

车端收到 ROS 消息时，用车辆主机的系统时间和 `header.stamp` 计算初始采样年龄，再用本机单调时钟累计后续等待时间。当有新鲜且尚未发送的样本，车辆按设定的频率上限回复。驾驶端以本机单调时钟记录请求发出时刻 `t0`，反馈截止时刻为 `t0 + (feedback.max_age_ms - sample_age_ms)`，所有量换算到同一时间单位。请求往返耗时和 Qt 排队都计入这个预算。默认预算为 300 毫秒，若车端报告年龄为 20 毫秒且请求发出 120 毫秒后收到响应，该值还可显示 160 毫秒。底盘反馈有效期无需跨主机比较系统时间。

同一会话各保留一条已认证驾驶连接与车辆连接。注册只建立状态通道，中继发送的 `control_route` 携带 `revision`、`epoch`、`vehicle_principal` 和 `request_id`；车辆在线但尚未接管时，principal 非空而 epoch/request_id 均为空。端点只接受当前连接上更新的事件版本。

驾驶端点击开始后生成 UUID，并调用 `request_takeover({request_id})`。服务端每个 session 只允许一个接管事务，向当前车辆发送 `takeover_requested`。车辆代理调用 Car_jetson 本地接管服务并持续发布 generation 绑定的本地租约，再用 `report_takeover_state` 上报阶段。只有当前车辆报告匹配的 `remote_ready(request_id, local_generation)` 后，中继才创建 route/epoch。申请可用 `cancel_takeover({request_id})` 取消；申请超时、任一端断线或凭据失效也会撤销事务并通知车辆释放本地控制权。

每个新 epoch 都同时在驾驶端和车端进入回中门控。驾驶端丢弃 route 创建前采集的输入，油门和转向未归零时不发送运动目标；制动输入可以被立即转成零油门、零转向的制动指令。车端 `ControlSupervisor` 在接受一条中立输入前不调用控制器执行运动值。执行后的 ACK 仍须与当前代次中已转发指令的序号、原始采样时间和时效相符，中继最多保留最近 64 个样本用于匹配。

驾驶端或车端可通过可靠消息 `stop_control({request_id, epoch})` 停止当前代次。中继先使 epoch 失效、清理待发命令，再通知车辆释放本地 generation；双方仍在线也不会自动分配下一代次。旧 request、旧 generation 或旧 epoch 不能改变新事务。输入/ACK 超时和执行失败会结束当前事务；再次控制需要新的接管请求。网络断线时，仍保持驾驶员控制意图的客户端可以在重连后生成新 request 重新申请，但仍须获得新的本地 READY、epoch 和回中。

`clock({})` 返回服务器 Unix 毫秒，可用于客户端时钟诊断；它不授予权限，也不能延长注册期限。未完成注册的连接会在 register_timeout_s 后关闭。旧协议仅在显式回环开发模式下运行，与认证 v2 使用不同 ALPN 约束。

## 传输实现边界

`rd-core.wire` 不依赖 QUIC；`rd-quic` 提供唯一组帧、请求/响应、任务与关闭逻辑。aioquic 1.3 缺少公开的强制取消定时器和替换未发 Datagram 队列 API，因此两处操作集中在 `rd_quic.compat`，版本固定为 1.3.0；升级必须通过真实连接、拥塞与关闭测试。应用不应散布这些私有字段访问。
