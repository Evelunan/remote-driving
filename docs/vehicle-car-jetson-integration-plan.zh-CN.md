# 车辆端接入 Car_jetson 的远程接管改造计划

记录日期：2026-12-04。状态：设计草案，尚未实施。

本文依据 2026-12-04 对以下两个**当前工作树**及现场 ROS 图的只读检查整理：

- `/home/akun/workspace/my-driving`
- `/home/akun/workspace/Car_jetson`

本文是本轮接入工作的唯一设计基线。以下旧文档记录的是早期过渡设想，已经过时，
其架构结论、实施状态和文件清单不作为本文依据：

- `remote-driving-exclusive-transition-plan.zh-CN.md`
- `remote-driving-profiled-converter-plan.zh-CN.md`
- `vehicle-command-arbitration-plan.zh-CN.md`

本次只新增计划文档，没有修改 `Car_jetson`、ROS2 安装产物、systemd 服务或实车运行
状态，也没有向车辆发布测试运动指令。

## 1. 改造结论

后续 `rd-vehicle` 要正式接入 `Car_jetson`，不能继续依赖操作者按照车辆端 README
手工拼装以下临时链路：

```text
手工启动 chassis_driver
手工启动 cmdvel_2_ecu
手工启动 rd-vehicle
```

第一阶段采用与 `Car_jetson` 当前进程所有权结构一致的**互斥接管**，不在本阶段实现
导航、远程驾驶和充电对接同时在线的通用仲裁器：

```text
常驻基础层：car-sensors.service
  └─ chassis_driver、/vehicle_status、基础传感器及健康监视器

受管导航层：ProcessManager 启动的 navigation2 进程组
  └─ command_mux + cmdvel_2_ecu(managed) + Nav2/对接控制

受管远程层：ProcessManager 启动的 remote_control 进程组
  └─ rd-vehicle control + cmdvel_2_ecu(remote_exclusive)
```

任意时刻只允许一个控制进程组持有 `/ecu` 出口。导航转远程必须经过停车、退出、
唯一发布者检查、重新启动和新输入代次确认，不能把远程服务的 HTTP 200 响应解释为
车辆已经完成接管。

`cmdvel_2_ecu` 不再通过不断增加 `require_xxx` 命令行开关适配远程模式。它应提供一个
启动后不可变的控制上下文，由集中策略明确区分公共门控和导航专属门控：

```text
managed          # 当前 Navigation2/充电对接进程组
remote_exclusive # 远程驾驶独占进程组
```

现有 `docking_mode` 是运行期速度标定和对接限值切换，继续由 `command_mux` 协调，不能
用它代替控制上下文。

## 2. 当前实际结构

### 2.1 常驻基础传感器和底盘

`Car_jetson` 当前规定 `car-sensors.service` 是生产基础设备的唯一生命周期所有者。
它通过：

```text
real_ws/src/launch_real/systemd/car-sensors.service
  → launch_real/sensors.launch.py
```

启动：

- `chassis_driver`；
- IMU、RoboSense、前后二维雷达、合并雷达和 GNSS；
- 静态 TF；
- 门锁及报警控制；
- `sensor_health_monitor`。

旧的 `launch_real/run.launch.py` 已被改成硬失败入口，说明生产环境不允许业务程序再
并行启动第二套底盘或传感器驱动。

`sensor_health_monitor` 发布 `/sensors_ready`。该状态同时检查 IMU、多线点云、前后
二维雷达、合并雷达、车辆状态和多组 TF，因此它表示“完整导航输入健康”，不是
“底盘可接受远程驾驶指令”。

### 2.2 导航和对接控制进程组

`multi_map_navigation` 的 `ProcessManagerNode` 负责启动和关闭 Navigation2 进程组。
当前 `nav2/launch/run.real_launch.py` 会创建：

- Nav2 生命周期节点；
- 深度感知及坑洞检测；
- `charging_dock/command_mux`；
- 相对对接控制器；
- 一个 `cmdvel_2_ecu`。

`command_mux` 在同一进程组内选择导航和对接输入，并通过服务协调转换器的
`docking_mode`。`cmdvel_2_ecu` 启动前取得 `/run/lock/car-ecu-publisher.lock`，用于阻止
第二个转换器同时创建 `/ecu` 发布者。

当前转换器内同时存在：

1. 所有控制来源都需要的公共保护；
2. 仅导航/对接受管进程需要的状态门控。

这两类职责尚未形成集中策略。

### 2.3 当前远程驾驶链路

`my-driving` 已经完成以下能力：

- `configs/vehicle.lan.yaml` 将 ROS 输出配置为 `/cmd_vel_remote`；
- `RCLpyCmdVelController` 按配置创建发布器；
- 认证控制路由使用会话 epoch 和序号拒绝旧包、乱序包；
- `ControlSupervisor` 独立监控输入超时和设备调用；
- 断线、路由替换、输入超时和关闭会请求零目标；
- `/vehicle_status` 可通过同一车辆会话回传驾驶端。

但当前远程控制仍是手工独立启动：车辆端 README 直接启动一个订阅
`/cmd_vel_remote` 的 `cmdvel_2_ecu`。这条链路没有进入 `Car_jetson` 的 ProcessManager
生命周期。

### 2.4 已确认的现场故障

2026-12-03/04 现场 ROS 图只有：

```text
/chassis_driver
/cmd_vel_publisher
/cmdvel_to_ecu
```

端点关系正常：

```text
/cmd_vel_remote：1 个发布者、1 个订阅者
/ecu：1 个发布者、1 个订阅者
/vehicle_status：1 个发布者、2 个订阅者
```

但 `/sensors_ready` 是：

```text
Publisher count: 0
Subscription count: 1  # cmdvel_to_ecu
```

转换器在 0.75 秒内收不到该心跳后锁存安全停车，因此持续输出：

```yaml
motor: 0.0
steer: 0.0
brake: true
shift: 2
```

这不是远程消息丢失，而是手工远程启动方式复用了导航专属门控，却没有启动该门控的
生产所有者。

### 2.5 当前远程请求流程的缺口

`multi_map_navigation/status_reporter.py` 当前在车辆长时间零速且任务仍为 running 时：

1. 向 `remote_driving_url` 发送 HTTPS 请求；
2. 收到 HTTP 200 后，逐个关闭 `navigation2`、`liosam`、`nav2_init_pose` 和
   `re_localization`。

当前流程没有：

- 原子化的接管事务和代次；
- 导航停车请求与实测停稳确认；
- 导航转换器退出及 `/ecu` 发布者消失确认；
- 远程控制进程组启动；
- 远程链路 ready/active 状态；
- 接管失败后的统一 `SAFE_STOP` 状态；
- 远程退出后的受控回收；
- 是否允许恢复导航的明确规则。

HTTP 200 只能表示远程平台接受了请求，不能表示本地控制链已经切换。

## 3. 改造目标与边界

### 3.1 本阶段必须完成

1. `rd-vehicle` 的控制组件成为 `Car_jetson` 可管理的正式进程，而不是现场手工命令。
2. ProcessManager 增加 `remote_control` 进程类型及独立代次。
3. 导航和远程转换器互斥，任意时刻最多一个 `/ecu` 发布者。
4. 使用单个控制上下文选择整组安全策略，不再逐项增加远程绕过开关。
5. 导航专属门控不再误伤 `remote_exclusive`。
6. 公共底盘保护在两个上下文中都不可关闭。
7. 导航转远程前确认新鲜、持续的实测静止。
8. 远程控制启用后必须使用新的控制代次，并先接受中立输入，不能重放接管前目标。
9. 远程断线、输入超时、进程退出或底盘反馈失效时进入可观测的安全停止状态。
10. 更新车辆端启动说明，使手工启动降级为调试入口，生产入口只指向
    `Car_jetson` 的受管流程。

### 3.2 本阶段不包含

- 导航、远程和对接同时在线并动态争夺控制权；
- 正式本地手柄输入；
- 修改底盘 CAN 协议或 `/ecu` 消息；
- 凭软件零速声明车辆已经物理停车；
- 未经厂商和实车验证的硬件 watchdog、实体急停或停车距离承诺；
- 远程结束后自动恢复旧导航任务。

## 4. 目标运行结构

### 4.1 常驻进程

```text
car-sensors.service
  ├─ chassis_driver
  ├─ sensor_health_monitor
  └─ 其他基础传感器及设备节点
```

`chassis_driver` 在导航和远程切换期间保持常驻，避免重复占用 CAN/UDP 设备。

媒体组件是否常驻可独立决定。车辆端现有进程隔离已经支持只运行 `media` 或
`control`，第一版建议：

```text
rd-vehicle media：可常驻
rd-vehicle control：只属于 remote_control 进程组
```

这样远程控制组件每次接管都会重新建立本地执行器、控制路由和 watchdog，不会把未被
消费期间的运动目标直接交给刚启动的转换器。若后续要求控制连接热备，再单独设计本地
输出授权接口，不能仅依靠“当时没有订阅者”。

### 4.2 导航进程组

```text
Nav2/对接控制
  → command_mux
  → /cmd_vel_selected
  → cmdvel_2_ecu(control_context=managed)
  → /ecu
  → chassis_driver
```

保持当前 `command_mux` 和 `docking_mode` 运行期切换方式。

### 4.3 远程进程组

```text
rd-vehicle --components control
  → /cmd_vel_remote
  → cmdvel_2_ecu(control_context=remote_exclusive)
  → /ecu
  → chassis_driver
```

远程进程组应由一个 launch 或等价的进程组入口统一启动和清理。任一必需子进程异常
退出，整个远程进程组都应进入失败清理，不能留下孤立转换器继续持有 `/ecu`。

## 5. 安全门控的集中策略

### 5.1 公共门控

以下保护对 `managed` 和 `remote_exclusive` 都必须启用，配置不得关闭：

| 门控 | 要求 |
| --- | --- |
| `/vehicle_status` | 持续新鲜，接收年龄不超过既定阈值 |
| 自动驾驶使能 | `is_autodrive=true` |
| 指令新鲜度 | `/cmd_vel` 输入持续更新，超时进入停止处理 |
| 数值合法性 | NaN/Inf 不得生成运动输出 |
| 最终限幅 | 速度、转角、挡位和低速补偿继续由同一转换核心处理 |
| 输出唯一性 | 必须持有 `/ecu` 进程锁，发现重复发布者拒绝进入 ready |
| 关闭行为 | 先请求安全停止，再释放发布器和进程锁 |

### 5.2 `managed` 专属门控

保持当前受管导航/对接进程组的行为：

- `/sensors_ready`；
- `/lio_sam/map_odom_status` 和定位恢复锁；
- `require_pothole_ready` 启用时的坑洞感知心跳；
- ProcessManager 对 LIO、生命周期节点、对接控制和传感器状态的运行期检查。

### 5.3 `remote_exclusive` 专属条件

远程独占不依赖以下导航状态：

- LIO 定位 `ACTIVE`；
- 完整 `/sensors_ready`；
- 坑洞深度相机和导航感知状态。

远程独占仍要求：

- `rd-vehicle control` 是本次 `remote_control` 进程组启动的实例；
- 认证路由使用新的 epoch；
- 接管完成后先收到中立输入；
- `/cmd_vel_remote` 只有预期的 `cmd_vel_publisher` 发布者；
- 指令、底盘反馈及自动驾驶状态持续新鲜。

ROS 节点名和发布者数量只能防止部署错误，不能作为密码学身份认证。远程身份认证继续
由 `rd-vehicle` 的 TLS、会话注册和控制路由完成。

### 5.4 防止以后继续增加 `require_xxx`

转换器内部建立集中门控注册表，例如：

```text
Gate.VEHICLE_STATUS       → common
Gate.AUTODRIVE            → common
Gate.COMMAND_FRESHNESS    → common
Gate.FINITE_INPUT         → common
Gate.OUTPUT_LIMITS        → common
Gate.LOCALIZATION         → managed
Gate.SENSORS_READY        → managed
Gate.POTHOLE_READY        → managed
```

实现约束：

1. `control_context` 只允许已知枚举值，未知值启动失败；
2. 每个 Gate 必须明确归入 `common` 或至少一个上下文；
3. 自动化测试检查所有 Gate 均已分类；新增 Gate 未分类时测试失败；
4. `common` 门控不能通过 YAML 或命令行移除；
5. 上下文启动后不可动态修改；
6. `docking_mode` 只改变转换参数，不改变上下文和门控归属；
7. 旧 `require_localization` 等散落开关完成迁移后不得继续作为远程现场接口。

## 6. 导航转远程的接管事务

### 6.1 状态机

ProcessManager 至少维护以下状态：

```text
NAVIGATION_ACTIVE
REMOTE_REQUESTED
STOPPING_NAVIGATION
WAITING_VEHICLE_STOP
STARTING_REMOTE
REMOTE_READY
REMOTE_ACTIVE
SAFE_STOP
FAILED
```

每次接管分配新的本地 generation/request_id。旧请求、晚到回调和旧进程退出事件不能
修改新一代状态。

### 6.2 接管步骤

1. `status_reporter` 检测到需要人工接管，只负责向远程平台发出请求。
2. HTTP 成功后调用 ProcessManager 的单一“进入远程接管”服务，不再自行循环关闭多个
   进程。
3. ProcessManager 锁定新的导航启动和地图切换事务。
4. 通过现有 `command_mux/set_stop` 请求停止，并清除导航/对接缓存指令。
5. 使用新鲜 `/vehicle_status.cur_speed` 连续确认车辆静止；不能只检查 `p_status`，也不能
   只依据已发布零 `Twist`。
6. 关闭整个 `navigation2` 进程组，并按现有依赖顺序处理 LIO 和定位进程。
7. 确认：
   - 原导航 launch 及必需子进程已经退出；
   - `/cmdvel_to_ecu` 不再存在；
   - `/ecu` 发布者数量为 0；
   - 没有未完成的旧关闭事务。
8. 启动 `remote_control` 进程组。
9. 等待并验证：
   - 只有一个 `cmdvel_to_ecu`；
   - `control_context=remote_exclusive`；
   - `cmd_vel_topic=/cmd_vel_remote`；
   - `/ecu` 为 1 个预期发布者、1 个底盘订阅者；
   - `/cmd_vel_remote` 为 1 个预期发布者、1 个转换器订阅者；
   - `/vehicle_status` 新鲜且 `is_autodrive=true`。
10. 为远程控制建立新的网络路由 epoch，并要求第一条可执行输入为中立输入。
11. 只有以上条件全部满足，才进入 `REMOTE_READY`；第一条新的有效运动指令执行后进入
    `REMOTE_ACTIVE`。

任何一步失败都进入 `SAFE_STOP` 或 `FAILED`，清理刚创建的远程进程组，不自动恢复旧
导航任务。

### 6.3 HTTP 与本地状态的语义

必须区分：

| 状态 | 含义 |
| --- | --- |
| HTTP 请求已接受 | 平台愿意安排远程驾驶，不代表本地切换完成 |
| 导航已停止 | 原控制进程组退出，不代表远程已就绪 |
| `REMOTE_READY` | 本地远程链路和底盘前置条件满足，仍未证明车辆运动 |
| `REMOTE_ACTIVE` | 新代次指令已执行，不代表实际速度与目标一致 |
| 已请求停车 | 软件发送了零目标或制动请求 |
| 实测静止 | 新鲜底盘速度连续满足阈值 |
| 物理安全停车 | 需要硬件契约和现场验证，不能由上述单一软件状态推出 |

## 7. 远程失效和退出

### 7.1 失效条件

任一条件触发停止和远程进程组回收：

- 认证控制路由断开或 epoch 被替换；
- 指令超过车辆端 `command_timeout_ms`；
- `/cmd_vel_remote` 超过转换器 `input_timeout_sec`；
- `/vehicle_status` 过期或时间异常；
- `is_autodrive=false`；
- `rd-vehicle control`、转换器或 launch 父进程退出；
- 出现第二个 `/ecu` 发布者或第二个预期外远程发布者；
- 设备调用阻塞或执行失败；
- ProcessManager 自身准备关闭。

### 7.2 停止顺序

1. `rd-vehicle` 的 `ControlSupervisor` 锁存失败并请求零目标；
2. ProcessManager 标记本次远程 generation 失效，拒绝后续旧回调；
3. 请求远程转换器停止输出并等待底盘新鲜反馈；
4. 回收整个远程进程组；
5. 确认 `/ecu` 发布者归零；
6. 保持 `SAFE_STOP`，等待人工处理或新的明确任务。

当前转换器在输入超时后会发送一次中性释放帧并停止占用底盘，而车辆端断线会先请求
一次零速制动。两者叠加后的真实 JD03 制动保持行为尚未完成实车契约确认，实施阶段
必须单独记录，不能在计划中假定车辆会持续驻车。

### 7.3 返回导航

第一版不自动恢复旧任务。恢复导航必须是新的显式事务：

1. 撤销远程控制路由；
2. 确认新的中立输入或远程进程已经失效；
3. 确认车辆持续实测静止；
4. 关闭远程进程组并确认 `/ecu` 发布者归零；
5. 按现有流程重新启动定位、LIO 和 Navigation2；
6. 使用新的导航 generation 和任务，不恢复旧缓存目标。

## 8. 计划修改范围

以下是按当前工作树推导的预计范围。实施前必须重新执行 `git status --short`，不能覆盖
`Car_jetson` 中现有的大量未提交开发内容。

### 8.1 `/home/akun/workspace/Car_jetson/real_ws`

`cmdvel_2_ecu`：

```text
src/driver/car_control/cmdvel_2_ecu/cmdvel_2_ecu/convert.py
src/driver/car_control/cmdvel_2_ecu/config/config.yaml
src/driver/car_control/cmdvel_2_ecu/config/docking_config.yaml
src/driver/car_control/cmdvel_2_ecu/test/test_docking_conversion.py
src/driver/car_control/cmdvel_2_ecu/README.md
```

主要工作：

- 增加并校验不可变 `control_context`；
- 抽取公共门控与上下文门控策略；
- 只在 `managed` 创建和检查导航专属订阅；
- 保持转换、限幅、制动和 `/ecu` 进程锁为共用实现；
- 增加门控分类完整性和两种上下文回归测试。

远程进程组 launch 的归属包在实施前确定。优先放入由 ProcessManager 明确拥有的包，
不要放进 `car-sensors.service` 的基础设备 launch，避免把任务控制和常驻硬件生命周期
重新混在一起。

### 8.2 `/home/akun/workspace/Car_jetson/multi_map_navigation`

预计涉及：

```text
src/multi_map_navigation/multi_map_navigation/process_manager.py
src/multi_map_navigation/multi_map_navigation/status_reporter.py
src/multi_map_navigation/config/navigation_config.yaml
src/multi_map_navigation/launch/...
src/multi_map_navigation/test/...
src/multi_map_navigation_msgs/srv/...
```

主要工作：

- 新增 `remote_control` 进程类型、generation、状态和健康检查；
- 新增单一远程接管事务服务；
- 统一停车、关闭导航、启动远程和失败清理；
- 将 `status_reporter` 改为调用接管服务，不再自行串行关闭多个进程；
- 防止导航启动、地图切换和远程接管并发；
- 记录当前模式、generation、失败阶段和拒绝原因；
- 增加并发、晚到回调、启动失败、重复发布者及清理测试。

### 8.3 `/home/akun/workspace/my-driving`

预计涉及：

```text
apps/vehicle/src/rd_vehicle/application/control_client.py
packages/rd-core/src/rd_core/control.py
apps/vehicle/src/rd_vehicle/main.py
apps/vehicle/README.md
configs/vehicle.lan.yaml
tests/test_control_supervisor.py
tests/test_control_clients.py
tests/test_configuration.py
```

主要工作：

- 明确 `--components control` 作为受管远程进程入口；
- 让直接控制路由在本次接管时使用新 epoch 并要求中立输入后才激活；
- 保留现有输入窗口、序号、超时和失败锁存；
- 为受管启动提供机器可读的 ready/active/failsafe 状态或等价健康判据；
- 更新生产启动说明，删除操作者手工管理底盘和转换器的长期用法；
- 保持媒体组件与控制组件可独立部署和回收。

是否新增本地 ROS 状态话题、服务或仅由进程管理器检查进程与端点，需要在实施阶段选定
一种方案。不得使用无时间戳、无法区分 generation 的普通 Bool 作为接管完成证明。

## 9. 分阶段实施

### 里程碑 0：冻结基线

1. 分别保存两个工作树的 `git status --short` 和相关 diff。
2. 保存现场节点、话题端点、参数、systemd 状态和实际安装路径。
3. 确认 `cur_speed` 的最终单位契约。
4. 确认 JD03 的 `brake`、`p_status`、指令中断和硬件 watchdog 行为。
5. 确认远程平台 HTTP 200、驾驶员分配和控制路由创建的真实时序。

### 里程碑 1：转换器上下文策略

1. 实现 Gate 注册表和上下文完整性校验。
2. `managed` 保持当前导航/对接行为。
3. `remote_exclusive` 只移除导航专属门控。
4. 两种上下文共享转换、公共门控和 `/ecu` 锁。
5. 完成无 ROS 节点的单元测试和 ROS 参数加载测试。

### 里程碑 2：受管远程进程组

1. 创建远程进程组 launch。
2. 将 `rd-vehicle --components control` 和远程转换器纳入同一清理边界。
3. ProcessManager 增加 `remote_control` 生命周期、代次和健康检查。
4. 验证任一子进程退出时整组回收。

### 里程碑 3：原子接管事务

1. 实现导航停车和持续实测静止确认。
2. 实现导航进程组退出与 `/ecu` 所有权释放确认。
3. 启动远程进程组并校验端点和参数。
4. 拒绝并发的导航启动、地图切换或第二次接管。
5. 所有失败路径落入 `SAFE_STOP`，不自动恢复旧任务。

### 里程碑 4：车辆端新代次和回中

1. 远程接管只接受新的控制路由 epoch。
2. 第一条可执行输入必须为中立输入。
3. 旧 epoch、旧序号、接管前缓存和晚到执行结果全部拒绝。
4. 输出 ready、active、failsafe 和原因供接管事务观测。

### 里程碑 5：状态报告与平台联动

1. `status_reporter` 只触发单一接管服务。
2. 分别上报“平台接受”“本地切换中”“远程就绪”“远程激活”和“接管失败”。
3. HTTP、ROS 服务和进程管理均不得长期阻塞订阅回调。
4. 失败可以按明确策略重新请求，但不能复用旧 generation。

### 里程碑 6：联合验证和文档切换

1. 完成两个工作区的配套版本、构建和部署记录。
2. 更新车辆端和 `Car_jetson` 正式启动说明。
3. 先完成无硬件和回环 ROS 验证，再进入台架或封闭场地。
4. 实车验收完成前保留“停车未物理确认”的明确提示。

每个里程碑应独立提交并通过对应测试，不把外部工作区既有未提交内容混入提交。

## 10. 验证计划

### 10.1 单元测试

- 所有 Gate 均已分类，新增未分类 Gate 导致测试失败；
- 未知 `control_context` 启动失败；
- `managed` 缺失定位、`/sensors_ready` 或必要坑洞状态时禁止运动；
- `remote_exclusive` 不因上述导航状态缺失而锁止；
- 两种上下文都拒绝过期车况、手动模式、过期指令和非法值；
- 远程新 epoch 必须先中立输入；
- 旧 epoch 和旧 generation 的回调无效；
- ProcessManager 接管各步骤失败后均完成清理；
- 重复接管、地图切换和导航启动不能并发成功。

### 10.2 无硬件 ROS 集成测试

使用模拟 `/vehicle_status` 和模拟转换器/控制进程验证：

1. 导航模式只有一个 `/ecu` 发布者；
2. 导航停车并退出后 `/ecu` 发布者归零；
3. 远程模式启动后恢复为一个预期发布者；
4. 切换过程中没有非零 `/ecu` 脉冲；
5. 导航专属心跳缺失不影响远程，但公共车况失效立即阻止远程；
6. 杀死远程任一子进程后整组退出；
7. 远程失败后不会自动重启旧导航任务；
8. 远程退出后旧命令不会在下一次 generation 重放。

### 10.3 现场只读检查

```bash
systemctl status car-sensors.service
ros2 node list --no-daemon
ros2 topic info /cmd_vel_remote --verbose --no-daemon
ros2 topic info /cmd_vel_selected --verbose --no-daemon
ros2 topic info /ecu --verbose --no-daemon
ros2 topic info /vehicle_status --verbose --no-daemon
ros2 topic info /sensors_ready --verbose --no-daemon
ros2 param get /cmdvel_to_ecu control_context
ros2 param get /cmdvel_to_ecu cmd_vel_topic
```

端点存在只表示通信发现成功，不能作为底盘已经执行或停车的证据。

### 10.4 台架和封闭场地

由具备现场安全条件的人员执行：

1. 车辆架空或使用封闭低速区域；
2. 验证导航到远程切换前确实停稳；
3. 验证接管前非中立输入不会造成运动；
4. 验证远程正常前进、倒车、转向和限幅；
5. 验证断网、停止输入、结束控制进程、车况过期和人工接管；
6. 测量停止响应、实际停车时间和距离；
7. 对照 `brake`、`p_status`、轮速和独立现场观测；
8. 验证失败后不能自动恢复旧目标。

## 11. 发布与回退

该改造跨越两个工作区，必须作为匹配版本联合部署：

1. 记录 `my-driving` 与 `Car_jetson` 的匹配提交和安装产物；
2. 部署前保存现有配置、systemd 单元和构建产物；
3. 先停止导航及远程控制进程，保持基础底盘服务处于已知状态；
4. 按依赖顺序构建消息、转换器、进程管理器和车辆端；
5. 先运行无硬件测试，再允许现场低速验证；
6. 回退时同时恢复双方代码、launch、配置和服务，不能只回退一侧；
7. 回退后重新确认 `/ecu` 只有一个发布者；
8. 任何版本不匹配、端点数量异常或停车语义不明时停止实车测试。

## 12. 实施前必须确认

1. `rd-vehicle control` 是由 ProcessManager 直接管理，还是由独立 systemd 服务管理并
   增加本地输出授权接口；第一版推荐前者。
2. 远程平台何时创建控制路由，控制进程在 HTTP 请求前还是请求后注册。
3. 驾驶端是否接受每次接管重新回中和建立新 epoch。
4. `cur_speed` 在当前车型、消息定义和驱动实现中的最终单位。
5. JD03 零 `Twist`、`Ecu.brake`、`p_status`、CAN 指令中断和真实停车之间的关系。
6. 远程失效后由谁决定恢复导航，第一版默认只能人工或新任务触发。
7. 远程进程的凭据、CA、token 和日志由哪个服务账户提供，禁止写入仓库。
8. `Car_jetson` 当前大量未提交修改的负责人、提交边界和可构建基线。

## 13. 完成标准

只有同时满足以下条件，才能把本阶段标记为完成：

- 生产运行不再需要手工启动第二个底盘驱动或手工拼接转换器参数；
- 导航与远程接管由 ProcessManager 的单一事务管理；
- 切换全过程 `/ecu` 最多一个发布者；
- `managed` 和 `remote_exclusive` 的门控分类集中、完整且有自动化测试；
- 导航专属门控不再阻止远程独占；
- 公共底盘保护在远程模式中全部保留；
- 接管后必须使用新 epoch 和中立输入；
- 所有失败路径均可观察、可清理且不自动恢复旧运动目标；
- 双方工作区的匹配版本、验证结果和回退步骤有记录；
- 台架或封闭场地完成实际停止行为验证，且文档没有把软件请求写成物理停车保证。
