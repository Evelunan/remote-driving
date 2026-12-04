# 驾驶端主动接管：my-driving 车辆端接入 Car_jetson 总体方案

记录日期：2026-12-04。状态：一期软件实现完成，待 ROS 联调、台架与实车验收。

本文依据 2026-12-04 对以下当前工作树、远端 `main` 和相关测试的检查整理：

- `my-driving`：本地与远端 `main` 均为 `280d1c3`，并纳入当前未提交配置差异；
- `Car_jetson`：本地与远端 `main` 均为 `e517c24`，并纳入当前导航、感知和
  `ProcessManager` 的未提交开发内容；
- 旧版 `vehicle-car-jetson-integration-plan.zh-CN.md`。

本文替代旧版同名方案，成为本轮接入工作的设计基线。旧版中“车辆检测异常后主动向
远程平台请求接管”的主流程移到二期；一期只实现：

> 驾驶员在 `my-driving` 驾驶端选择车辆并点击开始控制，由驾驶端发起一次接管事务；
> `Car_jetson` 在本机安全释放原控制链、建立远程执行链并明确返回就绪后，平台才允许
> 新代次驾驶指令到达车辆。

本轮实现只执行软件构建、单元测试和回环网络测试，没有启动真实底盘、导航或远控程序，也没有向车辆发布运动指令。`cur_speed` 单位、制动和 watchdog 的匹配车型验证仍是实车启用前置条件。

## 1. 结论

一期采用“常驻远控代理 + 本地互斥执行组 + 服务端接管事务”，不使用当前的自动配对即
开放控制路由，也不让 `status_reporter` 代表驾驶员触发远控。

```mermaid
flowchart LR
    D[驾驶端<br/>点击开始控制] -->|可靠接管请求| S[my-driving relay<br/>接管事务与鉴权]
    S -->|takeover_requested| A[rd-vehicle control<br/>常驻远控代理]
    A -->|BeginRemoteControl| P[Car_jetson<br/>ProcessManager]
    P -->|停车并释放| N[Navigation2 控制组]
    P -->|启动并检查| R[remote_control 执行组]
    R --> C[cmdvel_2_ecu<br/>remote_exclusive]
    C --> E[/ecu/]
    E --> H[chassis_driver]
    P -->|REMOTE_READY| A
    A -->|车辆就绪| S
    S -->|此时才创建 epoch| D
    D -.新代次控制数据.-> S
    S -.已授权数据.-> A
    A -. /cmd_vel_remote .-> C
```

核心约束如下：

1. `rd-vehicle control` 常驻在线，但没有本地接管授权时不能获得可执行控制路由；
2. 服务端只有在 `Car_jetson` 报告本次接管 `REMOTE_READY` 后才创建控制 epoch；
3. 导航与远控仍采用进程级互斥，任意时刻最多一个进程持有 `/ecu`；
4. 新 epoch 的第一条可执行输入必须回中，当前 direct-control 路径需要为此改造；
5. 断线、超时、进程退出或本地租约过期会撤销路由并进入安全停止回收；
6. 一期结束远控后不自动恢复旧导航任务；
7. 车辆自动发起远控请求不进入一期代码路径，只在协议中预留发起方字段。

## 2. 为什么要改变旧方案

### 2.1 当前控制路由过早创建

`my-driving` 当前 `Registry._refresh_route()` 在驾驶端和车辆端完成注册后立即创建
`ControlRoute` 和 epoch。驾驶端“开始控制”按钮只在本地把 `control_requested` 置为真，
不会向服务端申请车辆本地接管，也不知道 `Car_jetson` 是否已经释放导航控制链。

因此现状只能用于已经由人工提前拼好以下链路的场景：

```text
rd-vehicle → /cmd_vel_remote → cmdvel_2_ecu → /ecu → chassis_driver
```

它不能证明驾驶端点击开始时，车辆已经具备安全、唯一的远控执行通路。

### 2.2 整个车辆控制组件不能按需才启动

如果 `rd-vehicle control` 也只在 `remote_control` 进程组中按需启动，那么车辆离线时没有
已认证的控制面连接可以接收驾驶端请求，驾驶端无法唤起 `Car_jetson`。因此一期必须把
车辆端拆成两个生命周期：

- 常驻远控代理：认证注册、接管控制面、车况反馈和 `/cmd_vel_remote` 发布器；
- 临时远控执行组：`cmdvel_2_ecu(control_context=remote_exclusive)` 及其本地健康边界。

常驻发布器使用 volatile QoS，本地执行组启动后不会收到历史 `Twist`；服务端尚未创建
epoch 时代理也收不到控制 Datagram。两层约束同时存在，不能只依赖“当时没有订阅者”。

### 2.3 当前 direct-control 首包没有强制回中

`ControlSupervisor.begin_session()` 会进入 `WAITING_NEUTRAL`，但当前认证直连路径调用的
`begin_route()` 进入的是 `READY`。驾驶端也只在故障恢复时设置 `_needs_recovery_neutral`。
因此“每次接管新 epoch 必须先回中”尚未真正实现，一期必须同时修改驾驶端和车辆端，
不能只写在流程文档中。

### 2.4 车辆自动请求与一期目标冲突

`Car_jetson/status_reporter.py` 当前可能在任务 running 且长时间零速时：

1. 向 `remote_driving_url` 发 HTTPS 请求；
2. 收到 HTTP 200 后自行依次关闭导航、LIO 和定位进程。

这条路径没有本地接管 generation、没有 `/ecu` 所有权交接证明，也可能与驾驶端主动
接管并发。一期必须默认禁用这条自动触发和自行关进程逻辑。二期如需恢复，只能调用
同一套接管事务，不能另建一条旁路。

## 3. 当前可复用能力

### 3.1 my-driving

现有能力可以继续使用：

- QUIC TLS、角色/会话鉴权及可靠 RPC；
- 控制 Datagram 的 epoch、序号、时间窗和 ACK 关联；
- `ControlSupervisor` 的输入超时、执行串行化、失败锁存和停止请求；
- 驾驶端开始/停止按钮及 `waiting_*`、`active` 状态显示；
- `/vehicle_status` 在没有活动控制路由时仍可独立回传；
- `rd-vehicle` control/media 子进程隔离与 systemd 部署；
- ROS2 `/cmd_vel_remote` 发布器及底盘反馈订阅。

需要补充的是“接管事务”，不是重做整个控制协议和视频链路。

### 3.2 Car_jetson

现有能力可以继续使用：

- `car-sensors.service` 常驻持有 `chassis_driver` 和基础传感器；
- `ProcessManager` 的进程组、generation、取消、健康检查和残留进程检测；
- Navigation2 进程组中的 `command_mux + cmdvel_2_ecu`；
- `command_mux/set_stop` 的停车锁存和旧命令清理；
- `cmdvel_2_ecu` 的 `/run/lock/car-ecu-publisher.lock`；
- `/vehicle_status` 新鲜度、自动驾驶使能、指令超时、数值校验和最终限幅；
- 导航启动时对 `/sensors_ready`、定位和必需节点/进程的检查。

需要补充的是远控上下文、远控进程组和一个覆盖完整交接过程的本地事务。

## 4. 目标运行结构

### 4.1 常驻基础层

```text
car-sensors.service
  ├─ chassis_driver
  ├─ /vehicle_status
  ├─ sensor_health_monitor
  └─ 基础传感器和设备节点
```

该层在导航和远控切换期间不重启，避免重复占用 CAN、UDP 或串口设备。

### 4.2 常驻远控代理

生产环境独立监督：

```text
rd-vehicle --components control
  ├─ 已认证 QUIC 控制面
  ├─ /vehicle_status 反馈源
  ├─ Car_jetson 接管服务客户端和本地租约心跳
  └─ /cmd_vel_remote 发布器（无授权路由时不发布运动目标）
```

媒体组件继续独立运行，可以常驻，也可以按观看需求打开摄像头；它不承担本地接管授权。
一期控制可用性不以媒体进程存活代替，但驾驶端原有视频安全策略继续约束是否允许实际
操作。

### 4.3 导航执行组

```text
Nav2/对接控制
  → command_mux
  → /cmd_vel_selected
  → cmdvel_2_ecu(control_context=managed)
  → /ecu
```

`command_mux` 的 `docking_mode` 仍是导航组内部运行期切换，不等同于控制上下文。

### 4.4 远控执行组

```text
remote_control.launch.py
  └─ cmdvel_2_ecu(
       control_context=remote_exclusive,
       cmd_vel_topic=/cmd_vel_remote)
       → /ecu
```

`remote_control` 是 `ProcessManager` 正式管理的进程类型。转换器退出、锁获取失败或健康
检查失败时，整个远控 generation 失效。常驻 `rd-vehicle control` 不放入该进程组，否则
它在接管前无法接收请求。

## 5. 控制面协议

一期把注册、接管和行驶明确分开：

| 层级 | 含义 | 是否允许运动指令 |
| --- | --- | --- |
| registered | 驾驶端/车辆端已认证在线，可交换车况 | 否 |
| takeover pending | 驾驶端已申请，本地正在切换 | 否 |
| remote ready | 本地远控链和公共门控已检查 | 否，尚无 epoch |
| route issued | 服务端为本次事务创建新 epoch | 只允许新鲜回中输入解锁 |
| active | 回中已执行，后续新鲜控制得到 ACK | 是 |
| releasing/safe stop | 路由已撤销，正在停车或清理 | 否 |

### 5.1 协议修订

注册修订从 `direct-control/5` 升级到新的配套版本；Datagram v2 固定格式可以保持不变。
可靠控制面增加以下语义，最终命名以实现为准：

- 驾驶端 RPC：`request_takeover({request_id})`；
- 驾驶端 RPC：`cancel_takeover({request_id})`；
- 双端 RPC：`stop_control({request_id, epoch})`；
- 服务端到车辆事件：`takeover_requested`、`takeover_cancelled`；
- 车辆到服务端 RPC：`report_takeover_state`；
- 服务端到驾驶端事件：`takeover_state`；
- `control_route` 增加 `request_id`，并继续使用单调 `revision` 和新 epoch。

`request_id` 由驾驶端生成 UUID，用作重试幂等键；服务端把它绑定到已认证连接、session
和驾驶员 principal。车辆只能报告自己 session 的状态，驾驶端不能自行宣称车辆 ready。

### 5.2 服务端事务规则

每个 session 最多存在一个 pending takeover 或 active route：

1. 两端注册只建立状态通道，`control_route.epoch=null`；
2. 驾驶端发起请求，服务端验证车辆在线、无其他事务、凭据有效；
3. 服务端记录有界超时的事务并通知车辆；
4. 车辆报告 `REMOTE_READY(request_id, local_generation)` 前不创建路由；
5. ready 与当前 pending 精确匹配后才创建 epoch 并通知双方；
6. 驾驶端取消、任一端断开、凭据过期或事务超时都先撤销路由，再通知车辆释放本地控制；
7. 晚到 ready、旧 request、旧 generation、旧 epoch 和重复 stop 都必须幂等拒绝；
8. `stop_control` 后不再像当前实现那样自动为仍在线的双方创建下一条 route；再次控制必须
   重新发起接管事务。

服务端重启不恢复内存中的活动路由；两端断线后依靠车辆本地租约超时进入安全停止。

### 5.3 新代次回中

每次 route issued 后：

1. 驾驶端丢弃 route 创建前采集的输入，并显示“请回中”；
2. 驾驶端只发送 route 后采集的油门=0、转向=0样本；制动可为有效值；
3. 车辆端 `ControlSupervisor.begin_route()` 必须进入 `WAITING_NEUTRAL`；
4. 非中立首包可被记录但不能调用控制器；
5. 中立输入执行成功后才进入 `ACTIVE`；
6. 后续恢复也必须使用新 request、新 epoch 和新回中，不复用旧目标。

回中要在驾驶端和车辆端同时约束，服务端仅做路由和代次隔离。

## 6. Car_jetson 本地接管事务

### 6.1 ROS 接口

在 `multi_map_navigation_msgs` 中增加带 request/generation 的接口，不使用无代次普通 Bool：

- `BeginRemoteControl.srv`：快速返回 accepted、local_generation、state、reason；
- `EndRemoteControl.srv`：按 request_id 和 generation 撤销；
- `RemoteControlLease.msg`：远控代理按固定周期续租；
- `RemoteControlState.msg`：可靠、transient-local 发布状态、阶段和失败原因；
- `GetRemoteControlState.srv`：代理重连后读取当前快照。

`BeginRemoteControl` 只负责受理并启动后台事务，不能在 ROS 服务回调中阻塞几十秒。
代理拿到 generation 后立即开始续租。`ProcessManager` 使用接收时的单调时钟检查租约，
不信任消息自带墙钟。

### 6.2 本地状态机

```text
AUTONOMY_OR_IDLE
  → REMOTE_REQUESTED
  → STOPPING_NAVIGATION
  → WAITING_MEASURED_STOP
  → RELEASING_ECU_OWNER
  → STARTING_REMOTE
  → REMOTE_READY
  → REMOTE_ACTIVE
  → RELEASING_REMOTE
  → IDLE

任一步失败或租约失效 → SAFE_STOP
```

同一把全局模式锁必须覆盖：导航启动、地图切换、对接切换、远控接管和远控释放。
现有逐进程 lifecycle lock 不足以表达跨进程组的控制权事务。

### 6.3 驾驶端发起后的本地步骤

1. 校验 request_id、当前模式、租约源和无并发事务；分配 local_generation；
2. 阻止新的导航启动、地图切换和对接控制事务；
3. 若 Navigation2 控制组存在，调用 `/command_mux/set_stop` 锁存零目标并清除旧命令；
4. 使用新鲜 `/vehicle_status` 连续确认实测静止；只看已发布零 `Twist` 不算停稳；
5. 关闭 `navigation2` 进程组，确认父进程和必需子进程退出；
6. 确认旧 `/cmdvel_to_ecu` 消失、`/ecu` 发布者为 0、进程锁已释放；
7. 启动 `remote_control` generation；
8. 验证转换器上下文、话题、进程、节点、服务、发布者数量和公共底盘门控；
9. 确认远控代理租约仍新鲜，发布 `REMOTE_READY`；
10. 代理把 ready 上报服务端；服务端随后才创建控制 epoch；
11. 第一条新鲜回中输入执行后，由代理报告 `REMOTE_ACTIVE`。

关闭 LIO、重定位等不拥有 `/ecu` 的进程属于资源策略，不应替代步骤 5～6 的控制权证明。
一期可在远控期间停止这些进程以降低资源占用，但它们的退出条件和失败级别必须单独配置。

### 6.4 远控释放

正常停止顺序为：

1. 服务端先使 route/epoch 失效并丢弃待发 Datagram；
2. 车辆端 `ControlSupervisor` 请求零目标/制动；
3. 远控代理调用 `EndRemoteControl`；
4. `ProcessManager` 在转换器仍存活时请求其停止，并等待新鲜车况连续静止；
5. 关闭 `remote_control` 进程组；
6. 确认 `/ecu` 发布者归零并结束本地 generation；
7. 保持 `IDLE` 或 `SAFE_STOP`，不自动恢复旧导航任务。

若无法确认停车或进程组无法清理，状态保持 `SAFE_STOP` 并报告明确阶段，不得为了恢复
导航而忽略失败。

### 6.5 本地租约

远控代理在 `REMOTE_REQUESTED` 至释放完成期间续租。以下任一情况使租约失效：

- 车辆端 QUIC 连接断开或对应 takeover 被服务端撤销；
- `rd-vehicle control` 退出、卡死或 ROS 执行器失效；
- request_id/generation 不匹配；
- 心跳超过配置超时；
- 代理主动报告 failsafe。

租约失效后 `ProcessManager` 不等待网络恢复，立即进入本地停止和回收流程。ROS graph 中
的节点名和 request_id 用于防错与防迟到，不是身份认证；网络身份仍由 QUIC 证书、token
和服务端绑定保证。

## 7. cmdvel_2_ecu 控制上下文

新增启动后不可变枚举参数：

```text
managed
remote_exclusive
```

未知值启动失败。门控按集中策略分类，禁止继续增加现场用 `require_xxx` 绕过参数：

| 类别 | 门控 |
| --- | --- |
| common | `/vehicle_status` 新鲜、`is_autodrive=true`、指令新鲜、有限数、最终限幅、`/ecu` 进程锁、关闭停止行为 |
| managed | `/sensors_ready`、定位 ACTIVE/恢复条件；坑洞健康仍属于 Nav2/ProcessManager 策略 |
| remote_exclusive | 本次进程由 `remote_control` generation 启动、输入话题固定为 `/cmd_vel_remote` |

实现要求：

1. common 门控不能由 YAML 或命令行关闭；
2. 上下文启动后不可切换；
3. `docking_mode` 不改变上下文；
4. 两个上下文复用同一转换、限幅、挡位和锁实现；
5. 自动化测试保证每个 Gate 已归类，新增未分类 Gate 时测试失败；
6. `remote_exclusive` 不依赖完整导航传感器、LIO 或坑洞状态，但不能绕过车况和自动驾驶
   使能；
7. `/ecu` 锁获取失败或发现第二个发布者时，远控组不得进入 ready。

当前远控手册通过 `require_localization:=false` 只能绕过定位，仍会因缺少
`/sensors_ready` 被锁止；`control_context` 改造是解决该现场故障的正式方式。

## 8. 必须先解决的安全契约

### 8.1 cur_speed 单位冲突

当前两个仓库存在明确冲突：

- `Car_jetson/VehicleStatus.msg` 标注 `cur_speed` 为 km/h；
- `cmdvel_2_ecu`、`command_mux` 和对接控制多处使用 `cur_speed / 3.6`；
- `my-driving` 文档和车辆反馈实现按此前现场确认把 `cur_speed` 原值当作 m/s。

该冲突会使驾驶端显示和“实测静止”阈值至少一侧错误。处理要求：

1. 读取匹配车型底盘协议，并在架空或静态条件下对照 CAN 原值、ROS 值和独立测量；
2. 选定唯一单位后修改消息注释、所有生产消费者、配置和测试，不能只改本方案；
3. 在单位未闭环前可以完成无硬件开发，但不得进行真实运动验收；
4. 接管事务使用统一换算后的 SI 值判断停车，阈值和持续时间均配置、记录并测试。

### 8.2 制动与 watchdog

当前转换器对新鲜零指令可设置 `brake=true`，但输入超时的 neutral release 会清除 brake。
必须用匹配车型确认：

- 零 `Twist`、`Ecu.brake`、`p_status`、挡位和实际制动之间的关系；
- 转换器退出或 CAN 指令中断后底盘行为；
- 硬件 watchdog、实体急停和人工接管的真实优先级；
- 软件停止请求到实测静止的时间和距离。

在合同和现场验证完成前，文档只能写“已请求停止”或“底盘反馈确认静止”，不能声称
“物理安全停车”。

## 9. 故障处理

| 故障 | 必须行为 |
| --- | --- |
| 接管请求时车辆代理离线 | 服务端拒绝，不改变本地模式 |
| 本地停车超时 | 不启动远控，保持 SAFE_STOP |
| 导航转换器未退出或 `/ecu` 仍有发布者 | 不启动远控，报告 ownership_not_released |
| 远控转换器启动/锁失败 | 清理新 generation，不创建 epoch |
| ready 晚到或 request 已取消 | 服务端忽略，车辆收到取消并回收本地组 |
| 首包未回中 | 车辆不执行，驾驶端持续显示等待回中 |
| 输入/ACK 超时 | 撤销 route，代理请求停止，本地回收 |
| QUIC 或车辆代理退出 | 本地租约超时独立停止，不等待服务端 |
| `/vehicle_status` 过期或 `is_autodrive=false` | 立即禁止输出并进入停止/人工接管状态 |
| 第二个 `/ecu` 发布者 | 远控不 ready；运行期发现则 SAFE_STOP |
| ProcessManager 重启 | 检查残留进程和 `/ecu`，默认 SAFE_STOP，不恢复旧事务 |

所有状态都携带 request_id、local_generation、阶段和机器可读 reason。日志不得记录 token、
原始凭据或不受限控制载荷。

## 10. 实施范围

### 10.1 Car_jetson

预计修改：

```text
real_ws/src/driver/car_control/cmdvel_2_ecu/
  cmdvel_2_ecu/convert.py
  config/*.yaml
  test/*
  README.md

multi_map_navigation/src/multi_map_navigation/
  multi_map_navigation/process_manager.py
  multi_map_navigation/status_reporter.py
  config/navigation_config.yaml
  launch/remote_control.launch.py          # 新增
  test/*

multi_map_navigation/src/multi_map_navigation_msgs/
  msg/RemoteControlLease.msg               # 新增
  msg/RemoteControlState.msg               # 新增
  srv/BeginRemoteControl.srv                # 新增
  srv/EndRemoteControl.srv                  # 新增
  srv/GetRemoteControlState.srv             # 新增
  CMakeLists.txt
  package.xml
```

主要工作：控制上下文、远控 launch、全局模式事务、租约、状态发布、健康检查，以及默认
禁用 `status_reporter` 自动请求和自行关进程路径。

### 10.2 my-driving

预计修改：

```text
apps/server/src/rd_server/relay/
  registry.py
  control_service.py

apps/driving/src/rd_driving/
  app/control_client.py
  infrastructure/workers/control_system_thread.py
  main_window.py
  ui/widgets/control_panel.py

apps/vehicle/src/rd_vehicle/
  application/control_client.py
  infrastructure/controller/ros2_cmd_vel_controller.py
  infrastructure/controller/ros2_remote_control.py    # 新增
  main.py

packages/rd-core/src/rd_core/
  control.py
  wire.py
  settings.py

configs/*.yaml
tests/*
apps/vehicle/README.md
docs/control-protocol-v2.zh-CN.md
```

主要工作：服务端接管事务、route 延迟创建、驾驶端状态/UI、车辆端 ROS 接管桥、租约、
新 epoch 回中、配套协议修订和部署文档。

ROS 控制器、反馈订阅和接管桥应共享一个明确拥有的 rclpy context/node/executor，避免在
网络协程中阻塞 ROS 回调，也避免多个组件分别调用全局 `rclpy.shutdown()`。

## 11. 分阶段实施

### 里程碑 0：冻结契约和基线

1. 保存双方工作树状态、相关 diff、ROS graph 和安装路径；
2. 闭环 `cur_speed` 单位与 JD03 停车/制动/watchdog 契约；
3. 定义接管 RPC、ROS 消息、状态、超时和 reason 枚举；
4. 确认 `rd-vehicle` systemd 用户的 ROS_DOMAIN_ID、RMW、工作区 overlay 和日志权限；
5. 禁用生产配置中的车辆自动远控触发。

### 里程碑 1：Car_jetson 远控执行链

1. 实现 `managed`/`remote_exclusive` 集中门控；
2. 新增 `remote_control.launch.py`；
3. 加入 ProcessManager 进程类型、generation 和健康检查；
4. 通过本地测试服务完成“导航停止 → `/ecu` 归零 → 远控转换器唯一启动”；
5. 此阶段只用模拟 `/cmd_vel_remote`，不接入公网控制。

### 里程碑 2：本地接管事务和租约

1. 新增 Begin/End/State/Lease 接口；
2. 实现全局模式锁和后台状态机；
3. 实现实测静止、所有权释放、ready 和失败清理；
4. 实现代理/网络失效时的本地租约停止；
5. 将 `status_reporter` 的旧自动旁路关闭。

### 里程碑 3：my-driving 接管控制面

1. 服务端注册不再自动创建 route；
2. 实现驾驶端 request/cancel、车辆 state report 和服务端超时；
3. ready 后才创建 epoch；stop 后保持无 route；
4. 覆盖重复请求、并发驾驶端、断线、晚到状态和服务端重启测试；
5. 升级配套协议修订，旧客户端明确收到 `protocol_upgrade_required`。

### 里程碑 4：车辆代理与驾驶端 UI

1. `rd-vehicle control` 接入本地 ROS 服务、状态和租约；
2. 驾驶端按钮改为发起/取消真实接管事务；
3. UI 区分申请中、车辆停车中、切换中、等待回中、活动、释放和失败；
4. 双端强制 route 后新鲜回中；
5. 车况反馈在接管前、接管中和结束后保持可用。

### 里程碑 5：联合验证和发布

1. 回环 QUIC + 模拟 ROS 完成端到端自动化；
2. 再进行无轮运动的架空台架验证；
3. 最后在封闭低速场地验证实际控制与停止；
4. 记录匹配提交、安装产物、配置、验证数据和回退步骤；
5. 通过完成标准后，生产文档才删除手工拼装转换器的主流程。

每个里程碑在各自仓库独立提交，不能把 `Car_jetson` 当前其他未提交导航/感知修改混入
远控提交。

## 12. 验证计划

### 12.1 单元测试

- 注册双方后 route 仍为空；
- 未认证、错误角色、错误 session、重复 request 被拒绝；
- 只有当前车辆 principal 能报告 ready；
- ready 前任何控制 Datagram 都不能到车辆；
- stop 后不会自动生成下一 epoch；
- 旧 request/generation/epoch/回调不能改变新事务；
- `begin_route()` 必须先接受中立输入；
- 所有转换器 Gate 已分类，两个上下文公共保护一致；
- ProcessManager 每一阶段失败都可清理且状态原因正确；
- 租约超时独立于服务端触发本地停止；
- 自动远控请求默认关闭。

### 12.2 无硬件集成测试

使用真实 relay、驾驶/车辆客户端和模拟 ROS graph 验证：

1. 驾驶端登录后能看车况，但不能发送控制；
2. 点击开始后依次看到本地状态，ready 前 epoch 为空；
3. 导航转换器退出后 `/ecu` 为 0，再启动唯一远控转换器；
4. 切换过程中 `/ecu` 不出现非零脉冲；
5. 持续非中立输入不能激活，回中后才开始 ACK；
6. 断驾驶端、断车辆端、杀代理、杀转换器、停反馈和切手动模式均进入预期停止；
7. 故障后旧命令不会在下一次接管重放；
8. 远控结束后不自动恢复旧导航目标。

### 12.3 台架与封闭场地

由具备现场安全条件的人员执行：

1. 架空车轮或使用封闭低速区域，实体急停可立即操作；
2. 记录导航到远控交接前的实测停车过程；
3. 验证回中、前进、倒车、转向、限幅和底盘反馈；
4. 分别制造输入停止、网络中断、代理退出、转换器退出、车况过期和人工接管；
5. 测量停止请求、反馈静止和现场物理静止的时间/距离；
6. 对照 CAN、`/vehicle_status`、`/ecu`、轮速和独立现场观测；
7. 任何单位、制动或 watchdog 结果与契约不符时立即停止验收并回到 SAFE_STOP。

## 13. 发布与回退

该功能跨两个仓库，必须配套部署：

1. 记录 `my-driving` 和 `Car_jetson` 的匹配提交与协议修订；
2. 先部署消息和 Car_jetson 本地状态机，保持远控功能开关关闭；
3. 再部署 relay、驾驶端和常驻车辆代理；
4. 通过无硬件检查后才打开 `remote_takeover_enabled`；
5. 启用前确认 `/ecu` 只有当前预期发布者；
6. 回退时同时恢复双方代码、配置、launch、systemd 环境和协议版本；
7. 任一侧版本不匹配时拒绝接管，不做兼容降级；
8. 回退后仍须检查残留进程、`/ecu`、车辆静止和导航启动条件。

## 14. 一期完成标准

只有全部满足以下条件，一期才算完成：

- 驾驶端按钮发起的是服务端和车辆本地都可观察的接管事务；
- 车辆端注册在线不等于开放控制路由，Car_jetson ready 前没有 epoch；
- 生产环境不再依赖人工启动 `cmdvel_2_ecu` 或重复启动底盘驱动；
- 导航与远控切换全过程 `/ecu` 最多一个发布者；
- `managed` 和 `remote_exclusive` 门控集中、完整且有测试；
- 新 request、新 generation、新 epoch 和新鲜回中共同阻止旧指令重放；
- 正常停止和所有已列故障都能撤销 route、请求停止并清理远控进程组；
- 失败后不自动恢复旧导航任务；
- `status_reporter` 不会在一期自行发起远控或自行拆导航进程；
- `cur_speed`、制动和 watchdog 契约已通过匹配车型验证；
- 回环、模拟 ROS、架空台架和封闭低速场地均有可追溯记录；
- 双方匹配版本、部署与回退步骤已归档。

## 15. 二期演进接口

二期“车辆自动发起远控请求”复用同一接管事务：车辆只向平台提交带原因和现场状态的
`takeover_offer`，由平台分配/通知驾驶员，驾驶员接受后仍走本文的 Begin → Ready →
Epoch → Neutral → Active 流程。二期不得恢复 `status_reporter` 收到 HTTP 200 后直接关闭
多个进程的旧实现，也不得绕过一期建立的本地 generation、租约和 `/ecu` 所有权检查。
