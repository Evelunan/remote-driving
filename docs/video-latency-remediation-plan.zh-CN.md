# 四路视频延迟治理计划

## 目标

问题最初出现在使用 LAN 配置的四路视频会话中，连续运行约十分钟后画面明显落后。目标是让接收和显示路径在稳定负载下保持有界延迟。发生过载时优先显示新画面，允许丢帧。

当前代码检查发现，驾驶端应用缓存每路只保留最新帧，但 aiortc 1.14.0 的视频解码输入队列和解码后轨道队列均无容量限制。四路接收帧还会在同一个 asyncio 事件循环中依次转换为 BGR 并发布到应用缓存。相机时间戳在驱动读帧返回后生成，无法反映驱动内部可能存在的帧缓存。上述位置是待测的风险点，现场延迟根因尚未由逐层运行数据确认。

## 实施阶段

### 阶段一：建立逐层观测

先在本地实现并校验观测指标，然后在下一次 LAN 现场运行中采集修改队列前的基线，连续记录至少 30 分钟。核对车端、驾驶端和服务端实际加载的 LAN 配置及覆盖项，记录软件版本、相机协商参数、显示布局和网络路径。按视角每秒输出聚合指标，不保存图像内容。出现画面落后时标记时间与受影响的视角，比较该时刻前后各阶段的帧龄。若当轮未观察到症状，保留日志作为正常样本，等后续现场会话出现症状时对照。

- 车端记录读帧完成、编码排队、编码起止和 RTP 发送。驾驶端记录 RTP 收包、完整帧组装、解码、消费和唯一帧绘制。按连接代次、视角、SSRC 和 RTP 时间戳关联同一帧，分别统计包数和帧数。
- 记录解码输入队列、解码线程待投递帧、待执行投递通知和轨道队列的当前值、峰值及最老等待时间。
- 编码帧入解码器、解码输出、`track.recv()`、BGR 转换、缓存发布和 Qt paint 各阶段耗时。
- 接收事件循环与 Qt 主线程的最大调度延迟，以及当前进程 CPU、RSS 和线程数。
- 队列溢出丢弃、关键帧请求和解码器恢复计数。

保留车端单调时钟记录的读帧完成时间。另行记录驱动时间戳的来源、单位、起点及其代表的采集事件；只有确认与车端 `time.monotonic()` 同域或完成校准后，才用于计算帧龄。相机重开后重新校准，覆盖设备时钟归零的用例。车端与驾驶端通过现有 RTP 时钟探测关联，记录探测误差与无有效锚点的样本数。时钟不可用时继续报告各进程内耗时，使用外部录像同时拍摄 LED 和显示屏，核对真实画面年龄。

### 阶段二：限制解码后帧积压

aiortc 1.14.0 的解码线程会为每帧调用 `run_coroutine_threadsafe(output_q.put(frame), loop)`。在提交到事件循环之前合并投递：每轨一个最新帧槽、最多一个待执行唤醒通知。新帧覆盖槽内旧帧并计数，通知执行时取走最新帧。让取帧与更新通知状态保持同步，避免丢失唤醒。轨道消费侧也只保留一帧待取。结束信号独立于可覆盖的帧槽，关闭时唤醒消费者，旧连接的迟到通知不能发布到新连接。

该层淘汰的是已解码图像，不会破坏 VP8 后续帧的压缩参考关系。实现依赖 aiortc 的内部轨道队列，需要将适用版本纳入运行时检查，并通过当前依赖版本的专项回归。

### 阶段三：限制压缩解码输入积压

RTP 回调使用非阻塞入队。达到容量或帧龄上限时立即进入该轨的恢复流程，让事件循环继续处理其他视角与 RTCP。停止信号必须能在队满时送达，等待解码线程退出应移出接收事件循环。

过载时清理旧输入，作废恢复前仍在解码或待投递的输出，限频发送 PLI。等待期间丢弃依赖旧参考帧的 VP8 帧，由解码线程重置解码器并从完整关键帧恢复。以新鲜有效帧完成绘制作为恢复证据。测试覆盖首次 PLI 或关键帧丢失后的重试。若必须重建整个 peer，单独记录四路中断时间，并限制重建频率。

### 阶段四：减少四路接收循环的阻塞工作

根据阶段一测得的耗时判断 BGR 转换和缓存复制是否是消费瓶颈，再做针对性优化。优先消除重复复制，并评估解码输出格式到显示格式的转换成本。

若将帧转换移出接收 asyncio 循环，每路转换 worker 必须使用有界的最新帧槽，不能新增无界任务或线程池队列。保留帧所有权和只读快照约束，避免 UI 绘制时源内存被复用。

### 阶段五：核对相机驱动缓冲与实际负载

记录每路相机实际协商的分辨率、帧率、像素格式、驱动后端及缓冲设置结果。USB/OpenCV 路径需确认驱动是否接受 `CAP_PROP_BUFFERSIZE`。PyAV/V4L2 路径需检查驱动交付和 demux/decode 读取是否持续落后于当前采集。

主测负载取自现场实际生效的配置，相机尺寸和帧率以协商结果为准。仓库 `configs/vehicle.lan.yaml` 请求四路 640×480、30 FPS。若需判断前视分辨率的影响，可固定其余条件，对照前视 640×480 和 1280×720 两组结果。最初出现问题时的前视分辨率仍待现场记录确认。

## 验证与验收

本地可独立执行以下三项故障注入。即使合成视频或回环网络运行平稳，也可通过主动制造积压来验证队列边界、关键帧恢复和关闭行为。

1. 暂停接收事件循环，让解码线程连续产出带序号的帧。断言每轨待投递帧和待执行通知峰值均为 1；恢复后消费最新序号，覆盖计数与实际丢帧一致。
2. 仅减慢一路解码直至输入队满。确认该轨触发 PLI、其余三路仍绘制新帧；解除过载后从完整关键帧恢复，旧代次输出不再出现。
3. 分别在输入队满、输出待投递、消费者等待时关闭并重连。断言测试在预设超时内结束、线程退出、新连接只发布本代次的帧。

修复后沿用现场基线的 LAN 配置、设备、实际协商负载、显示布局与网络路径，再运行四路至少 30 分钟。报告每路接收/解码/绘制 FPS、各级队列深度与帧龄、过载恢复次数、CPU、RSS 和线程数。若修改前尚未捕获现场症状，报告本次运行达到的指标，并将原故障的根因与修复效果保留为待验证。

验收条件如下。

- 队列深度始终不超过配置容量，队列最老帧等待时间不持续增长。
- 每路按一分钟窗口报告采集到唯一帧绘制的 P95/P99、最大新帧间隔和时钟未知的样本数。建议首轮稳定负载以每窗 P99 小于 300 ms、最长新帧间隔小于 500 ms 为门槛，分别参考现有主视角的 `max_capture_age_ms` 和 `stale_frame_ms` 默认值。窗口首尾及整窗无帧均计入冻结；缺少有效帧龄证据的窗口标为未验证。
- 单路过载解除到该路首张新鲜有效帧完成绘制，建议首轮门槛为 1 秒；继续观察至少 500 ms，确认新帧持续绘制。记录恢复耗时、PLI 次数及同一时段其他视角的最大新帧间隔。上述时限为拟定验收值，正式测试前按设备和网络确认并固定。
- 四路同时显示时，CPU、温度和帧率满足目标设备的持续运行能力。
- 日志能区分采集、编码、网络/抖动、解码、应用消费和绘制阶段。

## 建议里程碑

1. 补齐两端同帧指标和故障注入测试，在目标设备取得修改前基线。按帧龄最先增长的位置选择修复项；若积压始于相机或编码端，优先处理该处并复测。
2. 实现并验证解码后最新帧有界队列。
3. 基于指标实现压缩帧队列的安全过载恢复。
4. 按实测热点优化像素格式转换、缓存复制或事件循环工作量。
5. 完成目标设备 30 分钟四路运行验收并记录结果。

每个里程碑分别运行对应的单元/集成回归，确认通过后独立提交。性能结论以目标设备的实测报告为准，本机合成视频测试用于可重复回归，不替代现场验收。

## 现场采集

三台主机使用同一提交与依赖锁。保留各自实际运行的 LAN YAML 和覆盖项。凭据沿用部署环境注入，采集归档只保存脱敏后的生效配置。先跑 `stock` 至少 30 分钟，保留现场配置原有的 `low_latency_vp8=true`。第二轮只把驾驶端的 `video_decode_mode` 切换为 `bounded`。需要隔离解码后投递的贡献时，可再用 `latest` 做一轮。默认模式为 `stock`，现场可以从原队列行为开始采样。

| 模式 | 接收策略 |
| --- | --- |
| `stock` | 沿用 aiortc 输入和输出队列，可独立开启观测 |
| `latest` | 每路保留一份解码线程待投递帧、一条待执行通知和一份轨道待取帧 |
| `bounded` | 加上 VP8 压缩输入容量与等待上限，默认每路 4 帧和 120 ms。超限后作废旧输出，等待完整关键帧，PLI 间隔至少 250 ms。协商到其他编解码器时记录警告并使用 `latest` |

下面命令从各主机仓库根目录运行。每轮使用新的目录名，示例首轮为 `lan-stock`。第二轮使用 `lan-bounded`，驾驶端将两处 `video_decode_mode=stock` 改成 `video_decode_mode=bounded`。如生产服务已有启动参数，在对应的生效配置和启动命令同时保留。Linux shell 示例使用绝对路径覆盖日志目录，避免相对路径随 YAML 路径改变。

服务端

```bash
run="$PWD/artifacts/lan-stock/server"
mkdir -p "$run"
git rev-parse HEAD > "$run/revision.txt"
uv run --locked --package rd-server rd-server --config configs/server.lan.yaml \
  --set "logging.directory=$run" --dump-config > "$run/effective.json"
uv run --locked --package rd-server rd-server --config configs/server.lan.yaml \
  --set "logging.directory=$run" > "$run/stdout.log" 2> "$run/stderr.log"
```

车端

```bash
run="$PWD/artifacts/lan-stock/vehicle"
mkdir -p "$run"
git rev-parse HEAD > "$run/revision.txt"
export RD_VIDEO_TRACE=1
uv run --locked --package rd-vehicle rd-vehicle --config configs/vehicle.lan.yaml \
  --set "logging.directory=$run" --dump-config > "$run/effective.json"
uv run --locked --package rd-vehicle rd-vehicle --config configs/vehicle.lan.yaml \
  --set "logging.directory=$run" > "$run/stdout.log" 2> "$run/stderr.log"
```

驾驶端，进入工作台后点击「连接视频」，确认四路可见，再记录稳态开始时间。Windows 使用 PowerShell 时，用下方等效命令。

```bash
run="$PWD/artifacts/lan-stock/driving"
mkdir -p "$run"
git rev-parse HEAD > "$run/revision.txt"
export RD_VIDEO_TRACE=1
uv run --locked --package rd-driving rd-driving --config configs/driving.lan.yaml \
  --set "logging.directory=$run" --set video_decode_mode=stock --dump-config > "$run/effective.json"
uv run --locked --package rd-driving rd-driving --config configs/driving.lan.yaml \
  --set "logging.directory=$run" --set video_decode_mode=stock --connect \
  > "$run/stdout.log" 2> "$run/stderr.log"
```

```powershell
$run = Join-Path $PWD 'artifacts/lan-stock/driving'
New-Item -ItemType Directory -Force $run | Out-Null
git rev-parse HEAD > "$run/revision.txt"
$env:RD_VIDEO_TRACE = '1'
uv run --locked --package rd-driving rd-driving --config configs/driving.lan.yaml --set "logging.directory=$run" --set video_decode_mode=stock --dump-config > "$run/effective.json"
uv run --locked --package rd-driving rd-driving --config configs/driving.lan.yaml --set "logging.directory=$run" --set video_decode_mode=stock --connect > "$run/stdout.log" 2> "$run/stderr.log"
```

有界模式保留驾驶辅助的图像新鲜度约束。现场只测视频时，保持车辆静止并只开启视频。每轮至少采满 30 分钟稳态，另外留出连接和关闭时间。记录出现异常的本地时刻、视角、可见画面、布局和连接状态。记录四路实际相机协商、直连或 TURN 路径，以及设备温度。可在另一终端运行 `v4l2-ctl --list-devices` 核对车端拓扑。用 `pidstat -h -u -r -t -p <media-pid> 1` 采集 Linux 车端媒体资源，PID 来自 `role=vehicle-media` 日志。Windows 上可用任务管理器或 `Get-Process -Id <pid> | Select-Object CPU,WorkingSet64,@{n='Threads';e={$_.Threads.Count}}` 补采原生线程数。

### 日志归档和缺失排查

| 进程 | LAN YAML 默认文件 | 上述命令的文件 |
| --- | --- | --- |
| 服务端 | `logs/server-lan/app.log` | `server/app.log` |
| 车端 supervisor | `logs/vehicle-camera-map/app.log` | `vehicle/app.log` |
| 车端 control 子进程 | `logs/vehicle-camera-map/control/app.log` | `vehicle/control/app.log` |
| 车端 media 子进程 | `logs/vehicle-camera-map/media/app.log` | `vehicle/media/app.log` |
| 驾驶端 | `logs/driving-lan/app.log` | `driving/app.log` |

- 用 `Logging configured role=… level=… file=… pid=…` 核对实际路径和进程。配置错误若发生在日志初始化之前，查 `stderr.log`。`--dump-config` 只写标准输出。未配置目录时项目日志使用 stderr。车端 supervisor 按启用组件创建子进程，各子进程日志位于自己的组件目录。
- 先确认对应动作真的执行。相机在有授权观众时才开始采集，空闲期间没有收发帧属于预期。逐帧 trace 需要两端启动前都设置 `RD_VIDEO_TRACE=1`。默认 INFO 会过滤 DEBUG，且部分高频活动只以 DEBUG 或 INFO 采样发出。单独检查短时 DEBUG 的结果，正式 A/B 两轮都保留 INFO。
- 启动、状态和告警等项目日志同时写入 `app.log` 和 stderr。`app.log` 最多保留三个轮转文件。Qt、OpenCV/FFmpeg、ROS 和其他库可能直接输出到控制台，或者使用自己的日志目录。归档 `stdout.log`、`stderr.log` 和 `app.log*` 供进程排查。对外分享前检查第三方日志和生效配置中的内部地址、设备路径、凭据引用等内容。
- 逐帧追踪写入独立的 `video-trace.log`。默认文件分别位于 `logs/vehicle-camera-map/media/` 和 `logs/driving-lan/`。运行时以 `Video trace file=…` 显示的路径为准。追踪文件按追加方式写入，完整保留本轮采集数据。每轮使用新目录，避免把不同轮次写入同一个追踪文件。
- 逐层 trace 只写帧元数据和计数，使用连接标识的散列、视角、SSRC 和 RTP 时间戳关联。令牌、私钥和图像不进入 trace。实际启动命令中的秘密沿用环境注入。

### 生成和对照报告

把各主机的运行目录汇集到同一轮目录下，保持 `vehicle/media/` 和 `driving/` 子目录。用 `--start-us` 指定驾驶端 `video_paint.base_us` 中与稳态开始对应的值，或用 `--skip-seconds` 从首条绘制观测窗口跳过启动阶段。下面示例以首条观测窗口后 60 秒开始，按实际记录调整。已有的旧版采集仍可传入当时的 `stderr.log`。

```bash
python scripts/report_lan_video.py \
  --vehicle artifacts/lan-stock/vehicle/media/video-trace.log \
  --driving artifacts/lan-stock/driving/video-trace.log \
  --skip-seconds 60 --minutes 30 --output artifacts/lan-stock/report.json
```

第二轮同样生成 `artifacts/lan-bounded/report.json`。优先比对每路 `paint_trace_coverage_s`、`clock_known` 和 `clock_unknown`，并确认实际模式。无有效帧龄样本或缺少日志覆盖的窗口标为未验证。完整覆盖且没有画面的窗口按整分钟冻结处理。统计最长新帧间隔时覆盖窗口首尾。逐窗对照接收、解码和绘制 FPS，读取到绘制的 P95/P99，队列峰值与采样到的最老等待、各阶段 P95/P99、恢复计数、CPU、RSS 和线程。按驾驶端时间轴查看 `recovery_events`，用同帧绘制记录核实恢复后的首帧及后续连续绘制。包数和 PLI 次数以日志批次结束时间归窗。

车辆读帧戳和驾驶端应用戳分别使用各自主机的时钟。网络估算通过 RTP 校时映射读帧时间并扣除车端读帧到末包发出的耗时。接收首包与发出末包是不同边界，值可能为负，结合组帧耗时和探测误差解读。PyAV 的 `AVFrame.pts × time_base` 只用于观察重开后重新锚定的交付漂移。它的起点和传感器采集事件需在设备上确认。没有有效校时证据时看进程内阶段耗时，用外部录像同时拍摄 LED 和显示屏，核实真实画面年龄。

本机回环验证覆盖接收循环暂停、单路慢解码、首个 PLI 和首个恢复关键帧丢失、输入满时关闭、等待消费时结束和新连接继续绘制。过载解除后持续观察四路绘制至少 500 ms。现场根因、四路 30 分钟验收和基于实测热点的转换优化仍待设备数据。阶段四保留现有 BGR 转换与只读缓存所有权，按基线中的 `bgr_conversion`、`publish_callback` 和调度延迟选择是否优化。

### 车端相机取帧节拍

PyAV 和 OpenCV 本地相机（数字设备索引或 `/dev/` 路径）处理完一帧后直接请求下一帧，由设备交帧。OpenCV 空读后等待一个配置帧周期再重试，防止断流时忙等。合成源和 OpenCV 文件或 URL 输入沿用软件节拍。相机仍按配置请求帧率，WebRTC 仍按配置的上限发送。

启动车端后，可用相机打开日志中的 `read_pacing=device` 确认设备节拍。2026 年 12 月 3 日的 PyAV 四路实机对照中，原软件节拍从第 2–3 分钟到第 14–15 分钟累计增加约 0.84–0.86 秒交帧漂移，设备节拍在同一时间范围内的变化不到 2 毫秒。两轮驾驶端都使用 `stock`。更换后端后，开启 `RD_VIDEO_TRACE=1` 并对照每路交帧漂移（存在驱动时间戳时）、收发帧率和外部录像中的画面延迟。
