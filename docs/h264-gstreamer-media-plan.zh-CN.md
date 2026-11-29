# 独立 H.264 媒体链路开发计划

记录日期为 2026-11-29。开发基线为 `main` 的 `300fd02`，本机验证面向 Intel Core i7-12700T、Linux V4L2 USB 相机和 VA-API。车辆媒体入口为 `rd-vehicle-h264`，驾驶端通过 `media_backend=gstreamer` 选择 H.264。两端沿用现有认证信令，当前默认媒体后端仍为 aiortc / VP8。

## 1. 目标与依据

实现独立的车端 H.264 媒体服务和驾驶端接收器。车端由 GStreamer 管理采集、解码、硬件编码、RTP 和 WebRTC，驾驶端由 GStreamer 接收和解码并交给现有 Qt 界面。现有 WSS 信令提供发布者认证、房间身份和 SDP/ICE 交换，QUIC 承担控制。现有 VP8 媒体服务作为实测基线和部署回退。

当前主机已用系统 FFmpeg 在 `/dev/dri/renderD128` 验证 VA-API H.264。四路 640×480@30 FPS 合成输入各编码 150 帧，两轮中位 CPU 占用为 VA-API 约 34%、每路单线程 `libx264` 约 137%，以一个逻辑核为 100%。每路实测码率约 791 和 765 kbps。该数据包含 VA-API 像素格式转换和上传，测量范围是 FFmpeg 编码阶段。用 GStreamer 接入后的 CPU、画质和真实显示延迟通过新一轮实机测量验收。

### 第一版技术栈

| 层 | 选型 |
| --- | --- |
| 车端运行时 | Ubuntu 22.04 Jammy 的 GStreamer 1.20 系列，沿用本机 1.20.3 核心版本与同系列发行版插件。 |
| 车端应用层 | 系统 Python 3.10.12 和 PyGObject（`gi.repository`）管理管线、信令和生命周期。为独立媒体服务准备可导入系统 GI 的 Python 环境。 |
| 采集与编码 | `v4l2src` 采集 USB MJPEG，`jpegdec` 软件解码，`videoconvert` 转 NV12。首选 Jammy 的 `vaapih264enc`，通过 VA-API 和 Intel 驱动在 `/dev/dri/renderD128` 编码。 |
| 媒体传输 | `h264parse`、`rtph264pay`、`webrtcbin` 和 libnice。四路共享一个 WebRTC 连接。WSS 信令沿用现有认证和房间协议。 |
| 驾驶端首版 | Windows 原生 GStreamer。用 `webrtcbin` 接收，`rtph264depay` 解包，`avdec_h264` 软件解码，`appsink` 向现有 Python / PyQt6 界面交付最新帧。在实际 Windows 驾驶主机上验证运行时、插件和语言绑定。 |
| 车辆控制 | 现有 Python 3.10 / ROS2 Humble 车端控制组件，通过独立的 QUIC 会话运行。 |

车端已通过 Ubuntu 软件源安装 `gstreamer1.0-vaapi`、`gstreamer1.0-plugins-bad`、`gstreamer1.0-nice` 和 `gir1.2-gst-plugins-bad-1.0`。系统 Python 实测可导入 `Gst`、`GstSdp`、`GstWebRTC` 和 `GstApp`，现有项目虚拟环境仍缺少 `gi`。实测硬编码使用 Intel `iHD` 驱动和 `/dev/dri/renderD128`。部署时还要核对媒体服务运行用户的设备访问权限。[Ubuntu Jammy VA 插件](https://packages.ubuntu.com/jammy/gstreamer1.0-vaapi)

Windows x64 可以在现有原生 CPython 环境安装官方 `gstreamer-bundle`，PyGObject 与 GStreamer 插件由同一套 Python wheels 提供。驾驶端优先使用 `avdec_h264`，本机实际使用 `openh264dec`。Windows 环境需执行 `--check-config` 并实际收流验收。[GStreamer 官方发行](https://gstreamer.freedesktop.org/download/) · [Windows Python wheel](https://pypi.org/project/gstreamer-python/1.28.9/) · [H.264 软件解码器](https://gstreamer.freedesktop.org/documentation/libav/avdec_h264.html)

## 2. 管线与进程

### 车端

```text
每路 USB 相机 → V4L2 读取 MJPEG → JPEG 解码 → NV12
  → 有界原始帧队列 → VA-API H.264 → H.264 解析 → RTP 分包
四路 RTP → 同一个 WebRTC 连接 → 驾驶端
```

车端四路统一请求 MJPEG 640×480@30 FPS。V4L2 枚举确认四路相机都支持此模式，同分辨率的原始 YUYV 只提供 20 FPS。YUYV 的 800×600@30 FPS 模式每路需要约 230 Mbps 的原始像素带宽，而前、左、右三路共用标称 480 Mbps 的 USB 2.0 集线器。第一版用 `jpegdec` 建立基线，后续将 JPEG 硬解作为单独的对照实验。

- 媒体服务在独立进程运行，独占所配置的相机设备。原始图像留在 GStreamer 管线内。应用层负责配置、信令、管线状态和诊断。
- 前视先以 640×480@30 FPS 请求相机，记录实际协商的尺寸、帧率和像素格式。[车辆相机配置](../configs/vehicle.lan.yaml#L50)
- 编码前的队列限制待处理帧，遇到背压优先处理最新原始帧。H.264 使用与 SDP 一致的 profile、level 和分包模式，关闭 B 帧，校验关键帧和 SPS/PPS 的发送。验证接收端请求关键帧后，编码器实际发出可恢复解码的帧。
- 首位授权接收者加入后打开设备，接收者离开后释放设备。单路相机故障时清除对应画面并尝试恢复设备，其余视角继续发送。车端媒体服务由服务管理器监护，控制组件通过现有 `rd-vehicle --components control` 独立运行。[车辆进程隔离](process-isolation.zh-CN.md) · [GStreamer RTP H.264 分包](https://gstreamer.freedesktop.org/documentation/rtp/rtph264pay.html)

### 驾驶端

```text
WebRTC → 每路 RTP 解包 → H.264 解码 → appsink → 最新帧 → Qt 绘制
```

- 接收器和车端独立部署。Qt 边界只交付最新帧及其视角、来源和采集时间。硬件解码可在基础链路稳定后单独测量。
- 为实际 LAN 丢包和抖动测试缓冲设置。GStreamer `webrtcbin` 文档给出的抖动缓冲默认值为 200 ms。记录实际缓冲和画面间隔，基于延迟与恢复结果选择配置。[GStreamer 缓冲设置](https://gstreamer.freedesktop.org/documentation/webrtc/index.html#webrtcbin:latency)

## 3. 两端接口

| 接口 | 第一版约定 |
| --- | --- |
| 信令和身份 | 使用现有 WSS 认证、房间、车辆 session 和服务端提供的发布者身份。车辆发 offer，驾驶端发 answer。用本项目的信令服务验证 SDP、ICE 候选交换和重连。 |
| 视角 | 车辆在 offer 中附带 `MID → front/back/left/right` 的映射。驾驶端校验 MID 对应本次协商的视频轨道，视角唯一。首版每个连接承载一路或四路视频。 |
| 时间 | 在采集侧记录单调时间，关联 payloader 实际发出的 RTP 时间戳。跨主机用时钟探测建立映射。优先验证现有 `rd-video-clock-v1` 消息格式能否复用，媒体框架各自实现时间戳采集。覆盖 RTP 时间戳回绕和重连重置，时间映射失效时画面年龄显示未知。 |
| 生命周期 | 断流、视角超时、发布者退出和重连时通知驾驶端，使对应画面过期或清空。接收回调按连接身份绑定，上一连接的帧不能覆盖当前连接。 |

服务端对同房间信令做角色和目标校验，转发原消息字段并填写权威 `from`，因此视角映射可随 offer 发送。画面源身份、实绘时间和采集年龄仍供界面判断画面健康，控制使用独立的 QUIC 会话。[信令转发](../apps/server/src/rd_server/signaling/services/room_manager.py#L149) · [现有采集时钟协议](../packages/rd-webrtc/src/rd_webrtc/video_timing.py#L6) · [画面健康规则](video-safety.zh-CN.md#画面来源与健康状态)

现有信令客户端依赖 aiortc 的 ICE 配置类型。实施时将认证 WebSocket 传输与 ICE 后端适配拆开，新媒体服务只依赖协议和传输，按 GStreamer 的接口配置 ICE。传输沿用现有 TLS 校验、Bearer 凭据和消息限制。车端和驾驶端按各自当前的连接处理 SDP 与 ICE，丢弃上一连接的迟到候选。[现有 WSS 客户端](../packages/rd-webrtc/src/rd_webrtc/signaling.py#L9)

## 4. 开发阶段

2026-11-29 车端单路实测中，前视相机以 MJPEG 640×480@30 FPS 协商，300 帧的实际采集帧率为 29.6 FPS。使用 `vaapih264enc rate-control=cbr bitrate=750`，输出 H.264 Constrained Baseline Level 3.0，实测约 769 kbps，300 帧通过 FFmpeg 解码。从采集到写文件的进程 CPU 占用约为一个逻辑核的 16%。本机两个 GStreamer `webrtcbin` 建连成功，接收的 60 帧也通过解码。跨主机 WSS 信令、Windows 收流和 Qt 显示安排在第二阶段。

| 阶段 | 工作 | 完成条件 |
| --- | --- | --- |
| 1. 运行环境与单路采集编码 | 选定同一发行版本的 GStreamer 运行时和插件，确认 V4L2、VA、RTP、`webrtcbin` 和 libnice 可用。在车端用真实前视相机跑采集和硬编，记录 VA 设备、驱动、实际 caps 与 H.264 参数。 | 真实相机持续输出可解码的 H.264，确认可用的硬编码后端和采集帧率。保存版本、运行命令和日志。 |
| 2. 单路端到端 | 接上现有认证信令，实现车端与 Windows 驾驶端最小收发、视角映射和时间戳，接入 Qt 前视显示。 | Windows 驾驶端收到前视画面，呈现状态和画面年龄有可验证的数据。拔断网络、重连和关闭后能恢复或释放设备。 |
| 3. 四路与恢复 | 四路放入一个 WebRTC 会话；完善各视角的队列、新鲜度和故障恢复。验证丢包、抖动、限带宽、重传以及关键帧恢复。如果部署要求 TURN，在该路径上重复连接与恢复测试。 | 四路稳定绘制，前视和辅助视角映射正确。单相机故障、媒体重启和断网重连时能识别过期画面，QUIC 控制会话按现有行为运行。 |
| 4. 实机性能与部署 | 在同一对设备上完成 VP8 与 H.264 A/B、连续运行和回退演练。若解码和内存搬运仍占较多 CPU，再单独验证 VA JPEG 解码与 NV12 VA 表面直连。 | 提交原始报告和部署说明，用实测收益及故障恢复表现决定是否切换默认媒体服务。 |

若 Jammy 的 `vaapih264enc` 在目标 Intel 驱动上无法注册或硬编码验证失败，重新选定一套包含 `vah264enc` 的较新 GStreamer 运行时，并重新验证整条单路管线。`vah264enc`、`vajpegdec` 从 1.22 起提供。[GStreamer 1.22 VA 插件说明](https://gstreamer.freedesktop.org/releases/1.22/#gstreamer-va-api-support)

## 5. 验收与回退

- **性能 A/B。** 在同一车端、驾驶端和网络下交替运行现用 VP8 与独立 H.264，保持四路相机模式、显示刷新和场景一致，预热后各测至少三轮。记录车端媒体进程 CPU、驾驶端 CPU、各路实际 RTP 码率与绘制 FPS、前视延迟 P50/P95/P99、卡顿、首帧和重连耗时。对比稳定阶段和恢复阶段，画质以相近实际码率下的运动画面为主。
- **时延口径。** 记录采集到编码、RTP 到解码、解码到绘制的分段耗时。软件端到端测量以同一帧关联和有效的跨主机时钟映射为基础。物理显示延迟可用高速相机同时拍摄光源和驾驶端显示屏测量。[现有测量口径](video-performance.zh-CN.md#时间与统计口径)
- **恢复。** 在四路负载下检查相机拔插、网络丢包和乱序、信令断开、媒体进程异常退出。验证完整关键帧恢复、迟到帧丢弃、相机句柄释放、重连资源回收和界面状态。选定部署参数前报告 CPU 收益、延迟变化和画质取舍。
- **回退。** 部署时选择一个媒体服务及与之匹配的驾驶端接收器。回退按停止 H.264 服务、确认摄像头已释放、恢复现用 VP8 服务及接收方式的顺序执行。控制进程通过独立入口运行。[车辆进程入口](process-isolation.zh-CN.md#配置和使用)

## 6. 本机验收结果

2026-11-29 在 Intel Core i7-12700T 主机上，以同一组四台 USB 摄像头、MJPEG 640×480@30 FPS、认证 WSS 和 Qt 离屏绘制测试。每个配置预热 4 秒，测量 10 秒，重复三次。下表为各轮中位数或注明的范围。[原始测试报告](../benchmarks/results/h264-local-20261129.json)

| 本机配置 | 整进程 CPU | 每路 RTP 载荷 | 前视绘制年龄 P50 / P95 / P99 | 前视首帧 | 各路绘制 FPS 范围 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 当前 VP8，启用 `low_latency_vp8` | 173.02% | 686.0 kbps | 16.6 / 24.1 / 28.9 ms | 420 ms | 30.00–30.10 |
| H.264，750 kbps / 50 ms 缓冲 | 149.01% | 758.3 kbps | 55.1 / 63.4 / 67.5 ms | 903 ms | 29.99–30.10 |
| H.264，680 kbps / 10 ms 缓冲 | 143.23% | 687.1 kbps | 54.8 / 62.4 / 65.9 ms | 875 ms | 29.96–30.09 |

CPU 的 100% 为一个逻辑核，含同一进程里的采集、编码、收发、解码和 Qt。VP8 从 PyAV 读取完成计时，H.264 从 V4L2/GStreamer PTS 计时。这两个采集时点有差异，表中数据无法分解编码器、接收缓冲和采集计时对差值的各自贡献。10 ms 缓冲复测的前视 P95 只比 50 ms 试验低约 1 ms，两组 H.264 的目标码率也不同。画质和物理显示延迟待跨机器验收。

- **连续运行。** 四路各绘制 30.03 FPS，60 秒内没有超过 500 ms 的绘制间隔。测试退出后四台相机都已释放。
- **网络受损。** 在隔离的 Linux 网络命名空间注入 8 ms 延时、3 ms 抖动、1% 丢包、3% 乱序和 5 Mbps 限速。20 秒内四路持续恢复出帧，前视 26.34 FPS，P95 约 127 ms。后视和右视分别出现 3 次和 2 次超过 500 ms 的绘制间隔。
- **恢复与隔离。** 本机验证了 WSS 断线后重连、前视恢复、缺失的辅助相机恢复时健康视角继续收流，以及驾驶端 RTCP PLI 触发 VA-API IDR。媒体 WSS 中断期间，独立 QUIC 通道持续向模拟底盘交付新指令并获得回执。

使用仓库完整开发环境可重跑四路本机对照。H.264 测试所用 Python 要能导入车端系统 PyGObject。

```bash
.venv/bin/python scripts/benchmark_h264.py --backend vp8 --config configs/vehicle.lan.yaml --warmup 4 --seconds 10 --output artifacts/vp8-local.json
.venv/bin/python scripts/benchmark_h264.py --backend h264 --config configs/vehicle.lan.yaml --warmup 4 --seconds 10 --output artifacts/h264-local.json
```

当前 H.264 可显式启用，默认继续使用 VP8。Windows 收流、跨机器画质和物理显示延迟由实机联调确认后再评估默认切换。现场局域网配置无 TURN。

## 7. 启动与回退操作

### Linux 车端

在仓库根目录创建独立虚拟环境，使用系统 Python 读取系统安装的 PyGObject。命令沿用车辆配置里的房间、证书和令牌环境变量名。

```bash
uv venv --python /usr/bin/python3 --system-site-packages .rd-runtime/h264-venv
uv pip install --python .rd-runtime/h264-venv/bin/python -e packages/rd-core -e packages/rd-gst-media
export GST_VAAPI_DRM_DEVICE=/dev/dri/renderD128 LIBVA_DRIVER_NAME=iHD
.rd-runtime/h264-venv/bin/rd-vehicle-h264 --config configs/vehicle.lan.yaml --view front --check-config
.rd-runtime/h264-venv/bin/rd-vehicle-h264 --config configs/vehicle.lan.yaml --view front
```

省略 `--view front` 会发布配置中的四路。每路默认 CBR 750 kbps，可用 `--bitrate-kbps` 更改。驾驶端 RTP 抖动缓冲默认 50 ms，可用 `--set gstreamer_latency_ms=<毫秒>` 更改。H.264 启动前释放原媒体组件占用的相机。已有控制组件可通过 `rd-vehicle --config configs/vehicle.lan.yaml --components control` 独立启动。

作为服务运行时，可将 H.264 环境安装到 `/opt/remote-driving/<实例>/h264-venv`，用对应的 `/etc/remote-driving/<实例>-h264.env` 设置 `RD_CONFIG` 的绝对路径、配置中引用的令牌变量和 VA-API 环境变量。服务以 `rd-vehicle` 用户运行，依赖 `video` 和 `render` 组访问摄像头和渲染设备。报错并退出时由 systemd 重启。[车端媒体服务模板](../deploy/systemd/rd-vehicle-h264@.service)

### Windows 驾驶端

在原生 64 位 Windows PowerShell 中进入仓库根目录。使用与仓库配置匹配的原生 Python 及 `uv`，并先准备 `configs/driving.lan.yaml` 引用的 CA 文件和 `RD_OPERATOR_TOKEN`。

```powershell
uv sync --locked --package rd-driving --extra gstreamer
uv pip install --python .\.venv\Scripts\python.exe --index-url https://pypi.org/simple "gstreamer-bundle==1.28.9"
.\.venv\Scripts\rd-driving.exe --config configs\driving.lan.yaml --set media_backend=gstreamer --check-config
.\.venv\Scripts\rd-driving.exe --config configs\driving.lan.yaml --set media_backend=gstreamer --connect
```

进入工作台后点「连接视频」。单路先核对前视画面、视角标签和延迟显示，再启用四路检查画面映射。沿用原配置的控制、证书和身份校验。

回退时先关闭 H.264 车端进程，再运行 `rd-vehicle --config configs/vehicle.lan.yaml --components media`。驾驶端移除 `--set media_backend=gstreamer` 后重新启动车辆会话并连接视频。
