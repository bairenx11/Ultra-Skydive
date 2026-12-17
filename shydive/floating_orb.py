# -*- coding: utf-8 -*-
"""PyQt5 桌面置顶悬浮小球、字幕抽屉面板及点击涟漪指示器。"""

from __future__ import annotations

import ctypes
import math
from pathlib import Path
from typing import Any, Optional

from PyQt5.QtCore import QPoint, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QPainter, QPen, QRadialGradient
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import (
    QAction,
    QApplication,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

WDA_EXCLUDEFROMCAPTURE = 0x11
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
ICON_SVG_PATH = Path(__file__).resolve().parent / "assets" / "shydive_icon.svg"

STATE_META = {
    "idle": {"label": "待机（单击启动）", "ring": "#64748B", "dot": ""},
    "connecting": {"label": "连接中...", "ring": "#FBBF24", "dot": "#F59E0B"},
    "listening": {"label": "聆听与看屏中", "ring": "#38BDF8", "dot": "#0EA5E9"},
    "speaking": {"label": "语音回复中", "ring": "#34D399", "dot": "#10B981"},
    "acting": {"label": "GUI-Plus 操作中", "ring": "#FB7185", "dot": "#F43F5E"},
    "error": {"label": "连接异常（单击重连）", "ring": "#F87171", "dot": "#EF4444"},
}


def get_window_display_affinity(widget: QWidget) -> int:
    """读取窗口当前 Win32 DisplayAffinity（0x11 表示已对 AI 截屏彻底隐身）。"""
    try:
        hwnd = int(widget.winId())
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        aff = ctypes.c_uint(0)
        if user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(aff)):
            return int(aff.value)
    except Exception:
        pass
    return 0


def exclude_window_from_capture(widget: QWidget) -> bool:
    """调用 Win32 SetWindowDisplayAffinity 使 AI 截屏自动穿透隐藏悬浮球自身（需在 WA_TranslucentBackground 之前调用）。"""
    try:
        if get_window_display_affinity(widget) == WDA_EXCLUDEFROMCAPTURE:
            return True
        hwnd = int(widget.winId())
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        ret = bool(user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
        return ret and get_window_display_affinity(widget) == WDA_EXCLUDEFROMCAPTURE
    except Exception:
        return False


def _set_win32_click_through(widget: QWidget, enabled: bool) -> None:
    """动态增删 Win32 WS_EX_TRANSPARENT（不重建 HWND、零闪烁、不断 WDA_EXCLUDEFROMCAPTURE），防 AI 点击误点自己。"""
    try:
        hwnd = int(widget.winId())
        user32 = ctypes.windll.user32
        ex_style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
        if enabled:
            new_style = ex_style | WS_EX_TRANSPARENT | WS_EX_LAYERED
        else:
            new_style = ex_style & (~WS_EX_TRANSPARENT)
        if new_style != ex_style:
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
    except Exception:
        pass


class ClickRippleOverlay(QWidget):
    """在模拟点击物理坐标处闪现 0.35s 透明穿透扩散光圈。"""

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        # ClickRippleOverlay 仅闪现 0.35s 且频繁显隐重绘，不可叠加 WDA_EXCLUDEFROMCAPTURE（否则 Windows DWM 报 UpdateLayeredWindowIndirect 参数错误）
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.resize(84, 84)
        self._progress = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(20)
        self._timer.timeout.connect(self._tick)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)

    def trigger_at(self, px: int, py: int) -> None:
        # Qt 几何坐标需考虑逻辑 DPI 缩放
        screen = QApplication.screenAt(QPoint(px, py)) or QApplication.primaryScreen()
        dpr = screen.devicePixelRatio() if screen else 1.0
        lx = int(round(px / dpr)) - self.width() // 2
        ly = int(round(py / dpr)) - self.height() // 2
        self.move(lx, ly)
        self._progress = 0.0
        self.show()
        self._timer.start()

    def _tick(self) -> None:
        self._progress += 0.06
        if self._progress >= 1.0:
            self._timer.stop()
            self.hide()
            return
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        alpha = max(0, int(230 * (1.0 - self._progress)))
        radius = 8.0 + 30.0 * self._progress
        pen = QPen(QColor(244, 63, 94, alpha), 3.0)
        painter.setPen(pen)
        painter.setBrush(QColor(244, 63, 94, int(alpha * 0.18)))
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        painter.drawEllipse(QRectF(cx - radius, cy - radius, radius * 2, radius * 2))


class MiniDrawerPanel(QWidget):
    """双击悬浮球弹出的半透明对话字幕与指令测试抽屉。"""

    send_text_requested = pyqtSignal(str)
    toggle_session_requested = pyqtSignal()

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        exclude_window_from_capture(self)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(360, 320)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)

        card = QWidget(self)
        card.setObjectName("Card")
        card.setStyleSheet(
            """
            #Card {
                background-color: rgba(15, 23, 42, 228);
                border: 1px solid rgba(56, 189, 248, 120);
                border-radius: 14px;
            }
            QLabel { color: #E2E8F0; font-family: "Microsoft YaHei UI"; }
            QTextEdit {
                background-color: rgba(30, 41, 59, 190);
                color: #F1F5F9;
                border: 1px solid rgba(148, 163, 184, 60);
                border-radius: 8px;
                padding: 6px;
                font-size: 12px;
                font-family: "Microsoft YaHei UI";
            }
            QLineEdit {
                background-color: rgba(30, 41, 59, 220);
                color: #FFFFFF;
                border: 1px solid rgba(56, 189, 248, 110);
                border-radius: 8px;
                padding: 6px 10px;
                font-size: 12px;
                font-family: "Microsoft YaHei UI";
            }
            QPushButton {
                background-color: #0284C7;
                color: #FFFFFF;
                border: none;
                border-radius: 8px;
                padding: 6px 12px;
                font-size: 12px;
                font-family: "Microsoft YaHei UI";
            }
            QPushButton:hover { background-color: #0EA5E9; }
            """
        )
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 10, 12, 10)
        card_layout.setSpacing(8)

        header = QHBoxLayout()
        self._status_label = QLabel("Shydive · 待机")
        self._status_label.setFont(QFont("Microsoft YaHei UI", 10, QFont.Bold))
        self._toggle_btn = QPushButton("启动")
        self._toggle_btn.setFixedWidth(64)
        self._toggle_btn.clicked.connect(self.toggle_session_requested.emit)
        header.addWidget(self._status_label)
        header.addStretch(1)
        header.addWidget(self._toggle_btn)
        card_layout.addLayout(header)

        self._log_box = QTextEdit()
        self._log_box.setReadOnly(True)
        self._log_box.setPlaceholderText("实时对话字幕与 GUI-Plus 坐标动作日志...")
        card_layout.addWidget(self._log_box, 1)

        input_row = QHBoxLayout()
        self._input_edit = QLineEdit()
        self._input_edit.setPlaceholderText("也可直接输入指令（回车发送）...")
        self._input_edit.returnPressed.connect(self._on_send)
        send_btn = QPushButton("发送")
        send_btn.setFixedWidth(56)
        send_btn.clicked.connect(self._on_send)
        input_row.addWidget(self._input_edit, 1)
        input_row.addWidget(send_btn)
        card_layout.addLayout(input_row)

        root.addWidget(card)
        self._streaming_ai = False

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        exclude_window_from_capture(self)

    def _on_send(self) -> None:
        text = self._input_edit.text().strip()
        if not text:
            return
        self._input_edit.clear()
        self.hide()  # 发完指令立刻收起抽屉，避免挡在屏幕正中截胡 AI 点击
        self.send_text_requested.emit(text)

    def set_state_label(self, state: str) -> None:
        meta = STATE_META.get(state, STATE_META["idle"])
        self._status_label.setText(f"Shydive · {meta['label']}")
        self._toggle_btn.setText("停止" if state in ("connecting", "listening", "speaking", "acting") else "启动")

    def append_line(self, line: str) -> None:
        self._streaming_ai = False
        self._log_box.append(line)

    def append_ai_delta(self, delta: str) -> None:
        cursor = self._log_box.textCursor()
        cursor.movePosition(cursor.End)
        if not self._streaming_ai:
            cursor.insertText("\n[AI] ")
            self._streaming_ai = True
        cursor.insertText(delta)
        self._log_box.setTextCursor(cursor)
        self._log_box.ensureCursorVisible()

    def finish_ai_line(self, full_text: str) -> None:
        if not self._streaming_ai and full_text:
            self._log_box.append(f"[AI] {full_text}")
        self._streaming_ai = False


class DebugInspectorWindow(QWidget):
    """三脑实时调试悬浮窗（状态机 + 后勤 + 参谋 + 操作主机，严格开启 WDA_EXCLUDEFROMCAPTURE 对 AI 截屏隐身）。"""

    visibility_changed = pyqtSignal(bool)

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
        )
        exclude_window_from_capture(self)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(430, 620)
        self._drag_origin: Optional[QPoint] = None
        self._host_history: list[str] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)

        card = QWidget(self)
        card.setObjectName("DbgCard")
        card.setStyleSheet(
            """
            #DbgCard {
                background-color: rgba(15, 23, 42, 232);
                border: 1px solid rgba(56, 189, 248, 125);
                border-radius: 12px;
            }
            QLabel { color: #E2E8F0; font-family: "Microsoft YaHei UI"; }
            QTextEdit {
                background-color: rgba(30, 41, 59, 195);
                color: #F1F5F9;
                border: 1px solid rgba(148, 163, 184, 55);
                border-radius: 7px;
                padding: 5px;
                font-size: 11px;
                font-family: "Microsoft YaHei UI";
            }
            QPushButton#CloseBtn {
                background-color: rgba(51, 65, 85, 180);
                color: #CBD5E1;
                border: none;
                border-radius: 6px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton#CloseBtn:hover { background-color: #EF4444; color: #FFFFFF; }
            """
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(6)

        # 标题栏
        hdr = QHBoxLayout()
        title_lbl = QLabel("Shydive 双脑实时调试面板（截屏隐身）")
        title_lbl.setFont(QFont("Microsoft YaHei UI", 9, QFont.Bold))
        title_lbl.setStyleSheet("color: #7DD3FC;")
        close_btn = QPushButton("×")
        close_btn.setObjectName("CloseBtn")
        close_btn.setFixedSize(22, 22)
        close_btn.clicked.connect(self._on_close_clicked)
        hdr.addWidget(title_lbl)
        hdr.addStretch(1)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        # 状态机紧凑单行栏
        self._fsm_lbl = QLabel("【状态机】总目标=- | 阶段=待命 | 方向=CONTINUE")
        self._fsm_lbl.setWordWrap(True)
        self._fsm_lbl.setStyleSheet(
            "background-color: rgba(30, 41, 59, 200); color: #94A3B8; "
            "border-radius: 6px; padding: 4px 6px; font-size: 11px;"
        )
        lay.addWidget(self._fsm_lbl)

        # 1) 后勤卡片（青色）
        self._lg_hdr = QLabel("【后勤 · Logistics】待命中")
        self._lg_hdr.setStyleSheet("color: #38BDF8; font-weight: bold; font-size: 11px;")
        self._lg_box = QTextEdit()
        self._lg_box.setReadOnly(True)
        self._lg_box.setPlaceholderText("等待后勤生成软件机制与大方向手册...")
        lay.addWidget(self._lg_hdr)
        lay.addWidget(self._lg_box, 2)

        # 2) 原参谋卡片保留隐藏占位以防旧回调崩溃，面板仅展示双脑（后勤 + 操作主机）
        self._sf_hdr = QLabel("【定性参谋 · Staff】已移除")
        self._sf_hdr.setStyleSheet("color: #FBBF24; font-weight: bold; font-size: 11px;")
        self._sf_box = QTextEdit()
        self._sf_box.setReadOnly(True)
        self._sf_hdr.hide()
        self._sf_box.hide()
        lay.addWidget(self._sf_hdr)
        lay.addWidget(self._sf_box, 2)

        # 3) 操作主机卡片（玫红色）
        self._host_hdr = QLabel("【操作主机 · Host】待命中")
        self._host_hdr.setStyleSheet("color: #FB7185; font-weight: bold; font-size: 11px;")
        self._host_box = QTextEdit()
        self._host_box.setReadOnly(True)
        self._host_box.setPlaceholderText("等待主机决策动作、Think 与最近执行流水...")
        lay.addWidget(self._host_hdr)
        lay.addWidget(self._host_box, 2)

        root.addWidget(card)
        self._dock_right()

    def _dock_right(self) -> None:
        try:
            screen_obj = QApplication.primaryScreen()
            if screen_obj is None:
                return
            screen = screen_obj.availableGeometry()
            x = screen.right() - self.width() - 16
            y = screen.top() + 68
            self.move(max(screen.left() + 8, x), max(screen.top() + 8, y))
        except Exception:
            pass

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        exclude_window_from_capture(self)

    def _on_close_clicked(self) -> None:
        self.hide()
        self.visibility_changed.emit(False)

    def set_click_through(self, enabled: bool) -> None:
        _set_win32_click_through(self, bool(enabled))

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag_origin = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_origin is not None and (event.buttons() & Qt.LeftButton):
            self.move(event.globalPos() - self._drag_origin)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag_origin = None
            event.accept()

    def update_panel(self, role: str, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        r = (role or "").strip().lower()
        if r == "fsm":
            goal = str(payload.get("goal") or "-")[:28]
            phase = str(payload.get("phase") or "-")[:16]
            scr = str(payload.get("screen") or "-")[:16]
            dire = str(payload.get("directive") or "-")
            self._fsm_lbl.setText(f"【状态机】目标={goal} | 界面={scr} | 阶段={phase} | 方向={dire}")
        elif r == "logistics":
            st = str(payload.get("status") or "-")
            model = str(payload.get("model") or "-")
            ver = payload.get("version")
            dt = payload.get("dt")
            ts = str(payload.get("updated_at") or "")
            meta = f"{model}"
            if ver is not None:
                meta += f" v{ver}"
            if dt is not None:
                meta += f" dt={dt}s"
            if ts:
                meta += f" @ {ts}"
            self._lg_hdr.setText(f"【后勤 · Logistics】{st} ({meta})")
            txt = str(payload.get("text") or "").strip()
            if txt:
                self._lg_box.setPlainText(txt)
        elif r == "staff":
            st = str(payload.get("status") or "-")
            model = str(payload.get("model") or "-")
            ver = payload.get("version")
            dt = payload.get("dt")
            ts = str(payload.get("updated_at") or "")
            stage = str(payload.get("stage") or "")
            meta = f"{model}"
            if ver is not None:
                meta += f" v{ver}"
            if dt is not None:
                meta += f" dt={dt}s"
            if stage:
                meta += f" · {stage}"
            if ts:
                meta += f" @ {ts}"
            self._sf_hdr.setText(f"【Todo参谋 · Staff】{st} ({meta})")
            if st == "已就绪":
                lines = []
                scene_facts = payload.get("scene_facts") or payload.get("scan")
                if scene_facts:
                    lines.append(f"实景发现：{scene_facts}")
                direction = payload.get("direction") or payload.get("strategy")
                if direction:
                    lines.append(f"阶段方向：{direction}")
                principles = payload.get("todos") or payload.get("stage_goals") or payload.get("principles")
                if isinstance(principles, list) and principles:
                    lines.append("动作化Todo：")
                    for idx, item in enumerate(principles, start=1):
                        lines.append(f"  {idx}. {item}")
                if payload.get("avoid"):
                    lines.append(f"避坑警示：{payload['avoid']}")
                if lines:
                    self._sf_box.setPlainText("\n".join(lines))
        elif r == "host":
            step = payload.get("step", "?")
            act = str(payload.get("action") or "-")
            tgt = str(payload.get("target") or "")
            coord = payload.get("coord")
            coord_end = payload.get("coord_end")
            coord_disp = f"{coord}->{coord_end}" if coord_end is not None else f"{coord}"
            dt = payload.get("dt")
            cache = payload.get("cache")
            scr = str(payload.get("screen") or "")
            ts = str(payload.get("updated_at") or "")
            think = str(payload.get("think") or "")
            think_mode = str(payload.get("think_mode") or "⚡极速")
            lg_ver = int(payload.get("lg_ver") or 0)
            lg_tag = f"后勤v{lg_ver}" if lg_ver > 0 else "无后勤"
            self._host_hdr.setText(
                f"【操作主机 · Host】[{think_mode}|{lg_tag}] #{step} {act} p={coord_disp} dt={dt}s cache={cache} ({scr} @ {ts})"
            )
            row = f"[{ts}] [{think_mode}|{lg_tag}] #{step} {act} p={coord_disp}「{tgt}」({scr})"
            self._host_history.append(row)
            self._host_history = self._host_history[-6:]
            view_lines = []
            if think:
                view_lines.append(f"最新思考：{think}")
            view_lines.append("近期指令流：")
            view_lines.extend(reversed(self._host_history))
            self._host_box.setPlainText("\n".join(view_lines))


class FloatingOrbWindow(QWidget):
    """桌面置顶透明呼吸灯悬浮球。"""

    toggle_session_requested = pyqtSignal()
    toggle_echo_guard_requested = pyqtSignal(bool)
    toggle_vision_requested = pyqtSignal(bool)
    toggle_planner_requested = pyqtSignal(bool)
    toggle_pen_mode_requested = pyqtSignal(bool)
    toggle_debug_window_requested = pyqtSignal(bool)
    clear_annotations_requested = pyqtSignal()
    send_text_requested = pyqtSignal(str)
    quit_requested = pyqtSignal()

    def __init__(self, echo_guard: bool = True, planner_enabled: bool = True) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
        )
        exclude_window_from_capture(self)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        # 156x156 宽阔透明画布：中心 72x72 透明云朵，四周留足 42px 供氤氲雾气范围感扩散
        self.setFixedSize(156, 156)

        self._svg_renderer = QSvgRenderer(str(ICON_SVG_PATH))
        self._state = "idle"
        self._mic_level = 0.0
        self._phase = 0.0
        self._echo_guard = echo_guard
        self._vision_enabled = True
        self._planner_enabled = planner_enabled
        self._pen_mode = False
        self._debug_window_visible = True
        self._drag_origin: Optional[QPoint] = None
        self._press_pos: Optional[QPoint] = None
        self._moved_distance = 0

        self.drawer = MiniDrawerPanel()
        self.drawer.send_text_requested.connect(self.send_text_requested.emit)
        self.drawer.toggle_session_requested.connect(self.toggle_session_requested.emit)

        self.ripple = ClickRippleOverlay()

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self._on_anim_tick)
        self._anim_timer.start()

        # 默认停靠在桌面上方中央（与官方 Skydive 演示位置一致）
        self.reset_to_top_center()

    def reset_to_top_center(self) -> None:
        """复位到主屏桌面上方中央。"""
        screen = QApplication.primaryScreen().availableGeometry()
        x = screen.left() + (screen.width() - self.width()) // 2
        y = screen.top() + 2
        self.move(x, y)
        if self.drawer.isVisible():
            self._reposition_drawer()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        exclude_window_from_capture(self)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.drawer.close()
        self.ripple.close()
        super().closeEvent(event)

    def set_state(self, state: str) -> None:
        self._state = state if state in STATE_META else "idle"
        _set_win32_click_through(self, self._state == "acting")
        self.drawer.set_state_label(self._state)
        self.update()

    def set_mic_level(self, level: float) -> None:
        self._mic_level = max(0.0, min(1.0, float(level)))

    def trigger_click_ripple(self, px: int, py: int) -> None:
        self.ripple.trigger_at(px, py)

    def _on_anim_tick(self) -> None:
        speed = 0.14 if self._state in ("speaking", "acting", "connecting") else 0.07
        self._phase = (self._phase + speed) % (math.tau * 10)
        self.update()

    def _reposition_drawer(self) -> None:
        screen = QApplication.primaryScreen().availableGeometry()
        # 优先贴紧中心云朵的正下方居中展开，底部放不下时翻转到上方
        dx = self.x() + (self.width() - self.drawer.width()) // 2
        dx = max(screen.left() + 8, min(screen.right() - self.drawer.width() - 8, dx))
        dy = self.y() + int(self.height() * 0.78)
        if dy + self.drawer.height() > screen.bottom() - 8:
            dy = max(screen.top() + 8, self.y() + int(self.height() * 0.22) - self.drawer.height())
        self.drawer.move(dx, dy)

    def toggle_drawer(self) -> None:
        if self.drawer.isVisible():
            self.drawer.hide()
        else:
            self._reposition_drawer()
            self.drawer.show()
            self.drawer.raise_()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        # 仅中心 40px 云朵核心响应点击，四周透明雾气区全部忽略，防止边缘误触自启/自停
        dx = event.pos().x() - self.width() * 0.5
        dy = event.pos().y() - self.height() * 0.5
        if (dx * dx + dy * dy) > (40.0 * 40.0):
            event.ignore()
            return
        if event.button() == Qt.LeftButton:
            self._press_pos = event.globalPos()
            self._drag_origin = event.globalPos() - self.frameGeometry().topLeft()
            self._moved_distance = 0
            event.accept()
        elif event.button() == Qt.RightButton:
            self._show_context_menu(event.globalPos())
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_origin is not None and (event.buttons() & Qt.LeftButton):
            delta = (event.globalPos() - self._press_pos).manhattanLength()
            self._moved_distance = max(self._moved_distance, delta)
            self.move(event.globalPos() - self._drag_origin)
            if self.drawer.isVisible():
                self._reposition_drawer()
            event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            if self._moved_distance <= 5:
                self.toggle_session_requested.emit()
            self._drag_origin = None
            self._press_pos = None
            event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.toggle_drawer()
            event.accept()

    def _show_context_menu(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        act_toggle = QAction("停止对话" if self._state != "idle" else "启动对话与看屏", self)
        act_toggle.triggered.connect(self.toggle_session_requested.emit)
        menu.addAction(act_toggle)

        act_drawer = QAction("隐藏字幕面板" if self.drawer.isVisible() else "打开字幕与文字指令面板", self)
        act_drawer.triggered.connect(self.toggle_drawer)
        menu.addAction(act_drawer)

        act_center = QAction("回到桌面上方中央", self)
        act_center.triggered.connect(self.reset_to_top_center)
        menu.addAction(act_center)

        menu.addSeparator()
        act_echo = QAction("防回声模式（AI说话时静音麦克风）", self, checkable=True)
        act_echo.setChecked(self._echo_guard)
        act_echo.toggled.connect(self._on_echo_toggled)
        menu.addAction(act_echo)

        act_vision = QAction("实时桌面视频流参考", self, checkable=True)
        act_vision.setChecked(self._vision_enabled)
        act_vision.toggled.connect(self._on_vision_toggled)
        menu.addAction(act_vision)

        act_planner = QAction("启用 DeepSeek 视觉大脑", self, checkable=True)
        act_planner.setChecked(self._planner_enabled)
        act_planner.toggled.connect(self._on_planner_toggled)
        menu.addAction(act_planner)

        menu.addSeparator()
        act_pen = QAction("开启桌面画笔模式（绘制/加文本框）", self, checkable=True)
        act_pen.setChecked(self._pen_mode)
        act_pen.toggled.connect(self._on_pen_mode_toggled)
        menu.addAction(act_pen)

        act_dbg = QAction("显示三脑调试窗口（后勤/参谋/主机）", self, checkable=True)
        act_dbg.setChecked(self._debug_window_visible)
        act_dbg.toggled.connect(self._on_debug_window_toggled)
        menu.addAction(act_dbg)

        act_clear_ann = QAction("清除桌面批注", self)
        act_clear_ann.triggered.connect(self.clear_annotations_requested.emit)
        menu.addAction(act_clear_ann)

        menu.addSeparator()
        act_quit = QAction("退出 Shydive", self)
        act_quit.triggered.connect(self.quit_requested.emit)
        menu.addAction(act_quit)

        menu.exec_(global_pos)

    def _on_echo_toggled(self, checked: bool) -> None:
        self._echo_guard = checked
        self.toggle_echo_guard_requested.emit(checked)

    def _on_vision_toggled(self, checked: bool) -> None:
        self._vision_enabled = checked
        self.toggle_vision_requested.emit(checked)

    def _on_planner_toggled(self, checked: bool) -> None:
        self._planner_enabled = checked
        self.toggle_planner_requested.emit(checked)

    def _on_pen_mode_toggled(self, checked: bool) -> None:
        self._pen_mode = checked
        self.toggle_pen_mode_requested.emit(checked)

    def set_pen_mode_checked(self, enabled: bool) -> None:
        self._pen_mode = bool(enabled)

    def _on_debug_window_toggled(self, checked: bool) -> None:
        self._debug_window_visible = checked
        self.toggle_debug_window_requested.emit(checked)

    def set_debug_window_checked(self, enabled: bool) -> None:
        self._debug_window_visible = bool(enabled)

    def _draw_mist_blob(
        self,
        painter: QPainter,
        x: float,
        y: float,
        radius: float,
        color_hex: str,
        center_alpha: int,
        mid_alpha: int,
    ) -> None:
        """绘制单团边缘彻底透明渐隐的柔光雾气团。"""
        c = QColor(color_hex)
        grad = QRadialGradient(x, y, radius)
        c.setAlpha(center_alpha)
        grad.setColorAt(0.0, c)
        c.setAlpha(mid_alpha)
        grad.setColorAt(0.45, c)
        c.setAlpha(0)
        grad.setColorAt(1.0, c)
        painter.setPen(Qt.NoPen)
        painter.setBrush(grad)
        painter.drawEllipse(QRectF(x - radius, y - radius, radius * 2.0, radius * 2.0))

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        meta = STATE_META.get(self._state, STATE_META["idle"])

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        t = self._phase
        pulse = 0.5 + 0.5 * math.sin(t)
        energy = (
            self._mic_level
            if self._state == "listening"
            else (0.85 if self._state == "acting" else (0.7 if self._state in ("speaking", "connecting") else 0.12))
        )

        # 1. 多层异步漂移“氤氲雾气”范围感动效（完全无外框边界感）
        if self._state == "idle":
            self._draw_mist_blob(painter, cx, cy + 2.0, 46.0, "#60A5FA", 36, 14)
        else:
            if self._state == "acting":
                # 执行态：6 团广域蓝青紫交织雾气 + 2 层弥散雾波
                mist_specs = [
                    ("#38BDF8", 0.0, 1.0, 18.0, 14.0, 56.0, 110, 48),
                    ("#3B82F6", 1.1, -0.8, 22.0, 16.0, 58.0, 105, 46),
                    ("#6366F1", 2.2, 0.7, 20.0, 19.0, 54.0, 96, 40),
                    ("#A855F7", 3.4, -1.1, 24.0, 15.0, 52.0, 82, 34),
                    ("#67E8F9", 4.5, 0.9, 17.0, 20.0, 50.0, 95, 38),
                    ("#2563EB", 5.3, -0.6, 15.0, 12.0, 62.0, 88, 36),
                ]
                for col, ph, spd, ox, oy, base_r, a0, a1 in mist_specs:
                    ang = t * spd + ph
                    bx = cx + math.cos(ang) * ox
                    by = cy + math.sin(ang * 1.15 + 0.5) * oy
                    br = base_r + 10.0 * math.sin(t * 1.4 + ph)
                    self._draw_mist_blob(painter, bx, by, br, col, a0, a1)

                # 两层错相由内向外扩散淡出的氤氲光雾涟漪波
                for wave_off in (0.0, 0.5):
                    prog = ((t / 2.2) + wave_off) % 1.0
                    wr = 32.0 + prog * 44.0
                    wa = int((1.0 - prog) * 115)
                    wc = QColor("#60A5FA")
                    wgrad = QRadialGradient(cx, cy, wr)
                    wc.setAlpha(0)
                    wgrad.setColorAt(0.45, wc)
                    wc.setAlpha(wa)
                    wgrad.setColorAt(0.75, wc)
                    wc.setAlpha(0)
                    wgrad.setColorAt(1.0, wc)
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(wgrad)
                    painter.drawEllipse(QRectF(cx - wr, cy - wr, wr * 2.0, wr * 2.0))
            else:
                # 聆听 / 说话 / 连接 / 异常态：4 团轻柔呼吸氤氲雾气
                palette = {
                    "listening": ("#38BDF8", "#0EA5E9", "#7DD3FC", "#6366F1"),
                    "speaking": ("#34D399", "#38BDF8", "#10B981", "#60A5FA"),
                    "connecting": ("#FBBF24", "#F59E0B", "#38BDF8", "#FDE68A"),
                    "error": ("#F87171", "#EF4444", "#FB923C", "#FCA5A5"),
                }.get(self._state, ("#38BDF8", "#60A5FA", "#7DD3FC", "#818CF8"))
                for idx, col in enumerate(palette):
                    ph = idx * 1.57
                    ang = t * (0.65 if idx % 2 == 0 else -0.55) + ph
                    amp = 10.0 + 7.0 * energy
                    bx = cx + math.cos(ang) * amp
                    by = cy + math.sin(ang * 1.2) * (amp * 0.8)
                    br = 46.0 + 10.0 * pulse + 8.0 * energy
                    self._draw_mist_blob(painter, bx, by, br, col, int(68 + 38 * energy), int(28 + 18 * energy))

        # 2. 居中渲染全透明云朵 SVG（执行/说话时带轻柔悬浮缩放呼吸）
        scale_pulse = 1.0 + (0.035 * math.sin(t * 1.8) if self._state == "acting" else (0.018 * pulse if self._state != "idle" else 0.0))
        icon_size = 72.0 * scale_pulse
        icon_rect = QRectF(cx - icon_size / 2.0, cy - icon_size / 2.0, icon_size, icon_size)
        if self._svg_renderer.isValid():
            self._svg_renderer.render(painter, icon_rect)

        # 3. 非待机状态在云朵右下外缘点缀一颗轻巧状态指示灯
        dot_hex = meta.get("dot", "")
        if dot_hex:
            dot_r = 4.8
            dx = icon_rect.right() - 10.0
            dy = icon_rect.bottom() - 10.0
            painter.setPen(QPen(QColor("#FFFFFF"), 1.6))
            painter.setBrush(QColor(dot_hex))
            painter.drawEllipse(QRectF(dx - dot_r, dy - dot_r, dot_r * 2.0, dot_r * 2.0))
