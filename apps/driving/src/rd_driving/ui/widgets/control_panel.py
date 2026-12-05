"""驾驶工作台的输入、反馈和连接侧栏。"""

from collections.abc import Callable

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from rd_core.wire import VehicleStatus
from rd_driving.interfaces.ui import IConnectionItem, ITheme

from ..components import ConnectionItem, DataCard, StatItem


class _SessionButton(QPushButton):
    def nextCheckState(self):
        # The session callback sets the checked state once the request is accepted.
        # A declined click must leave the previous state visible.
        pass


class ControlPanel(QFrame):
    """显示车辆反馈、驾驶端输入和连接状态。"""

    video_toggle_requested = pyqtSignal()
    control_toggle_requested = pyqtSignal()

    def __init__(self):
        super().__init__()
        self._media_reconnect_callback: Callable | None = None
        self._control_reconnect_callback: Callable | None = None
        self._usb_connect_callback: Callable | None = None
        self._action_buttons: dict[str, QPushButton] = {}

        self.setFixedWidth(328)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.setObjectName("controlPanel")
        self.setAccessibleName("驾驶操作、数据与连接")
        self._setup_ui()

    def _setup_ui(self):
        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(4)
        self._action_area = QFrame()
        self._action_area.setAccessibleName("会话操作")
        actions = QHBoxLayout(self._action_area)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        for name, text, signal, hint in (
            ("video", "连接视频", self.video_toggle_requested, "开启或关闭车辆视频"),
            ("control", "开始控制", self.control_toggle_requested, "开启、恢复或停止行驶控制"),
        ):
            button = _SessionButton(text)
            button.setCheckable(True)
            button.setAccessibleName(text)
            button.setAccessibleDescription(hint)
            button.setToolTip(hint)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumHeight(44)
            button.clicked.connect(signal.emit)
            self._action_buttons[name] = button
            actions.addWidget(button, 1)
        outer_layout.addWidget(self._action_area)

        self._scroll_area = QScrollArea()
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._scroll_area.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self._panel = QWidget()
        self._panel.setObjectName("controlPanelContent")
        self._layout = QVBoxLayout(self._panel)
        self._layout.setContentsMargins(0, 0, 3, 0)
        self._layout.setSpacing(4)

        self._setup_vehicle_status()
        self._setup_local_input()
        self._setup_connections()
        self._layout.addStretch()
        self._scroll_area.setWidget(self._panel)
        outer_layout.addWidget(self._scroll_area)

    @staticmethod
    def _section(title):
        card = DataCard(title)
        card.layout().setContentsMargins(6, 3, 6, 3)
        card.set_spacing(4)
        return card

    def _setup_connections(self):
        self._conn_card = self._section("系统连接")
        self._conn_card.set_spacing(2)
        self._connections: dict[str, ConnectionItem] = {
            "usb": ConnectionItem("控制设备"),
            "quic": ConnectionItem("数据通道"),
            "video": ConnectionItem("视频流"),
            "control": ConnectionItem("行驶控制"),
            "webrtc": ConnectionItem("WebRTC"),
            "signal": ConnectionItem("信令服务器"),
        }

        for conn in self._connections.values():
            self._conn_card.add_widget(conn)

        media_hint = "建立或重新连接信令与视频"
        for name in ("signal", "webrtc"):
            self._action_buttons[name] = self._connections[name].add_action(
                "重连", self._on_media_reconnect, media_hint
            )
        self._usb_connect_btn = self._connections["usb"].add_action(
            "连接", self._on_usb_connect, "探测并连接控制设备"
        )
        self._action_buttons["usb"] = self._usb_connect_btn
        self._usb_connect_btn.setEnabled(False)
        self._action_buttons["quic"] = self._connections["quic"].add_action(
            "重连",
            self._on_control_reconnect,
            "重连车辆状态的数据通道；保留设备和视频连接",
        )
        self.set_connection_status("video", False, "未连接")
        self.set_connection_status("control", False, "未开始")
        self.set_control_action(False, enabled=False)

        self._layout.addWidget(self._conn_card)

    def _setup_local_input(self):
        self._input_card = self._section("驾驶端输入")
        self._input_note = QLabel("输入：等待采样")
        self._input_card.add_header_widget(self._input_note)
        self._gear = StatItem("所选挡位")
        self._gear.setToolTip("所选挡位决定后续行驶方向。")
        self._input_stats = {
            "throttle": StatItem("油门输入", "%"),
            "brake": StatItem("制动输入", "%"),
            "steering": StatItem("转向输入", "%"),
        }
        self._input_stats["brake"].setToolTip("制动输入转换为零速请求。")
        self._command_state = StatItem("指令通道")
        self._command_state.setToolTip(
            "已连通表示收到车辆端控制接口的有效指令回执；"
            "未连通表示当前没有新鲜回执。车辆实际状态请看车辆反馈。"
        )
        self._command_delay = StatItem("指令延迟", "ms")
        self._command_delay.setToolTip("驾驶端输入采样到收到车辆端处理回复的耗时。")
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        metrics = (
            self._gear,
            self._input_stats["steering"],
            self._input_stats["throttle"],
            self._input_stats["brake"],
            self._command_state,
            self._command_delay,
        )
        for index, widget in enumerate(metrics):
            grid.addWidget(widget, index // 2, index % 2)
        self._input_card.add_layout(grid)
        self.clear_command_status()
        self._layout.addWidget(self._input_card)

    def _setup_vehicle_status(self):
        self._vehicle_card = self._section("车辆反馈")
        self._vehicle_note = QLabel()
        self._vehicle_card.add_header_widget(self._vehicle_note)
        self._vehicle_stats = {
            "speed_mps": StatItem("实际车速", "m/s"),
            "steering_deg": StatItem("转向角", "°"),
            "shift_level": StatItem("车辆挡位"),
            "is_autodrive": StatItem("驾驶使能"),
        }
        self._vehicle_stats["shift_level"].setToolTip(
            "车辆当前上报的挡位，与驾驶端所选挡位分别显示。"
        )
        self._vehicle_stats["is_autodrive"].setToolTip(
            "底盘驾驶使能反馈；远程驾驶指令下发需要此状态已使能，不表示正在自主驾驶。"
        )
        metrics = QGridLayout()
        metrics.setHorizontalSpacing(10)
        metrics.setVerticalSpacing(4)
        for column in range(4):
            metrics.setColumnStretch(column, 1)
        for column, key in enumerate((
            "speed_mps", "shift_level", "steering_deg", "is_autodrive"
        )):
            metrics.addWidget(self._vehicle_stats[key], 0, column, Qt.AlignmentFlag.AlignTop)
        self._vehicle_card.add_layout(metrics)
        self.clear_vehicle_status()
        self._layout.addWidget(self._vehicle_card)

    def set_vehicle_status(self, status: VehicleStatus):
        for key, item in self._vehicle_stats.items():
            value = getattr(status, key)
            if value is not None:
                if key == "is_autodrive":
                    value = "已使能" if value else "未使能"
                elif key == "shift_level":
                    raw_code = value
                    value = {1: "前进挡", 2: "空挡／停止", 3: "倒挡"}.get(
                        raw_code, "未知"
                    )
                    item.setToolTip(f"车辆上报的挡位：{value}；原始编码：{raw_code}。")
            item.set_value(value)
        partial = any(getattr(status, key) is None for key in self._vehicle_stats)
        self._vehicle_note.setText("反馈：实时，部分字段未知" if partial else "反馈：实时")

    def clear_vehicle_status(self, reason="反馈未接入"):
        for item in self._vehicle_stats.values():
            item.set_value(None)
        self._vehicle_stats["shift_level"].setToolTip(
            "车辆当前上报的挡位，与驾驶端所选挡位分别显示。"
        )
        self._vehicle_note.setText(reason)

    def get_widget(self):
        return self

    def apply_theme(self, theme: ITheme) -> None:
        self.setStyleSheet(
            f"""
            #controlPanel, #controlPanelContent {{
                background-color: {theme.bg_primary};
            }}
            """
        )
        self._scroll_area.setStyleSheet(
            f"""
            QScrollArea {{ border: none; background-color: {theme.bg_primary}; }}
            {theme.get_scrollbar_style()}
            """
        )

        for card in (self._vehicle_card, self._input_card, self._conn_card):
            card.apply_theme(theme)
        for name in ("video", "control"):
            self._action_buttons[name].setStyleSheet(theme.get_button_style())
        self._gear.apply_theme(theme, prominent_label=True, value_size=19)
        for item in self._input_stats.values():
            item.apply_theme(theme, prominent_label=True, value_size=19)
        self._command_state.apply_theme(theme, prominent_label=True, value_size=19)
        self._command_delay.apply_theme(theme, prominent_label=True, value_size=19)
        for key, item in self._vehicle_stats.items():
            if key == "speed_mps":
                item.apply_theme(theme, prominent_label=True, value_size=25)
            else:
                item.apply_theme(theme, value_size=16)
        for label in (self._input_note, self._vehicle_note):
            label.setStyleSheet(f"color: {theme.text_secondary}; font-size: 12px;")

    def get_connection_items(self) -> dict[str, IConnectionItem]:
        return self._connections

    def set_media_reconnect_callback(self, callback: Callable) -> None:
        self._media_reconnect_callback = callback

    def set_video_requested(self, requested, *, reconnect_pending=False):
        button = self._action_buttons["video"]
        button.setChecked(requested)
        button.setText("断开视频" if requested else "连接视频")
        button.setAccessibleName(button.text())
        for name in ("signal", "webrtc"):
            self._action_buttons[name].setEnabled(not reconnect_pending)

    def set_control_action(self, requested: bool, *, enabled=True):
        button = self._action_buttons["control"]
        button.setChecked(requested)
        button.setText("停止控制" if requested else "开始控制")
        button.setAccessibleName(button.text())
        button.setEnabled(enabled)

    def _on_media_reconnect(self):
        if self._media_reconnect_callback:
            self._media_reconnect_callback()

    def set_control_reconnect_callback(self, callback: Callable) -> None:
        self._control_reconnect_callback = callback

    def _on_control_reconnect(self):
        if self._control_reconnect_callback:
            self._action_buttons["quic"].setEnabled(False)
            if not self._control_reconnect_callback():
                self._action_buttons["quic"].setEnabled(True)

    def set_usb_connect_callback(self, callback: Callable) -> None:
        self._usb_connect_callback = callback

    def _on_usb_connect(self):
        if self._usb_connect_callback:
            self._usb_connect_btn.setEnabled(False)
            if not self._usb_connect_callback():
                self._usb_connect_btn.setEnabled(True)

    # === 便捷方法 ===

    def set_local_input(self, state, reason="输入：无效或已过期"):
        if state is None:
            self._gear.set_value(None)
            for item in self._input_stats.values():
                item.set_value(None)
            self._input_note.setText(reason)
        else:
            self._gear.set_value("R 倒挡" if state.reverse else "D 前进挡")
            self._input_stats["throttle"].set_value(abs(state.sample.throttle) * 100)
            self._input_stats["brake"].set_value(state.sample.brake * 100)
            self._input_stats["steering"].set_value(state.sample.steering * 100)
            self._input_note.setText("输入：有效")

    def set_connection_status(self, name: str, online: bool, text: str | None = None):
        """设置连接状态"""
        if name in self._connections:
            self._connections[name].set_status(online, text)
        if name == "usb":
            self._usb_connect_btn.setEnabled(not online and text == "未连接")
            if not online:
                self.set_local_input(None, "输入：设备未连接")
        elif name == "quic":
            self._action_buttons["quic"].setEnabled(text != "连接中")

    def set_command_status(self, elapsed_ms):
        self._command_state.set_value("已连通")
        self._command_delay.set_value(elapsed_ms)

    def clear_command_status(self):
        self._command_state.set_value("未连通")
        self._command_delay.set_value(None)
