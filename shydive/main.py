# -*- coding: utf-8 -*-
"""Shydive 开源主程序入口（OpenAI Skydive 工程控制论复刻，支持 GUI 悬浮球模式与 --smoke-test 链路自检）。"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path

from PyQt5.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import QApplication

# 兼容直接运行 python shydive/main.py
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shydive.annotation_overlay import DesktopAnnotationOverlay
from shydive.audio_io import AudioIOEngine
from shydive.coach_agent import CoachAgent
from shydive.config import load_config
from shydive.floating_orb import DebugInspectorWindow, FloatingOrbWindow, get_window_display_affinity
from shydive.gui_agent import GuiAgent
from shydive.input_injector import InputInjector
from shydive.planner_brain import PlannerBrain
from shydive.realtime_client import RealtimeSessionBridge
from shydive.screen_capture import ScreenCapturer, enable_dpi_awareness
from shydive.timeline_bus import ScreenWatcher, TimelineStore


class UiSignals(QObject):
    """跨线程安全回传信号到 Qt 主线程。"""

    state_changed = pyqtSignal(str)
    user_text = pyqtSignal(str)
    ai_delta = pyqtSignal(str)
    ai_done = pyqtSignal(str)
    log_msg = pyqtSignal(str)
    audio_out = pyqtSignal(bytes)
    audio_clear = pyqtSignal()
    click_ripple = pyqtSignal(int, int)
    annotate_cmd = pyqtSignal(dict)
    debug_update = pyqtSignal(str, dict)


class SkydiveAppController:
    """Shydive 主控制器：串联悬浮球 UI、音频引擎、Realtime 会话与 DeepSeek/Qwen4/GUI 执行器。"""

    def __init__(self) -> None:
        self.cfg = load_config()
        self.signals = UiSignals()
        self.timeline = TimelineStore()
        self.capturer = ScreenCapturer()
        self.screen_watcher = ScreenWatcher(self.capturer, self.timeline)
        self.injector = InputInjector(
            on_visual_click=lambda x, y: self.signals.click_ripple.emit(x, y)
        )
        self.gui_agent = GuiAgent(
            config=self.cfg,
            capturer=self.capturer,
            injector=self.injector,
            on_log=lambda m: self.signals.log_msg.emit(m),
        )
        self.coach_agent = (
            CoachAgent(
                config=self.cfg,
                on_log=lambda m: self.signals.log_msg.emit(m),
            )
            if self.cfg.use_coach_agent
            else None
        )
        self.planner_brain = PlannerBrain(
            config=self.cfg,
            capturer=self.capturer,
            gui_agent=self.gui_agent,
            timeline=self.timeline,
            screen_watcher=self.screen_watcher,
            on_annotate=lambda cmd: self.signals.annotate_cmd.emit(cmd),
            coach_agent=self.coach_agent,
            on_log=lambda m: self.signals.log_msg.emit(m),
        )
        self.bridge = RealtimeSessionBridge(
            config=self.cfg,
            capturer=self.capturer,
            gui_agent=self.gui_agent,
            planner_brain=self.planner_brain,
            timeline=self.timeline,
            screen_watcher=self.screen_watcher,
            use_planner_brain=self.cfg.use_planner_brain,
            on_state=lambda s: self.signals.state_changed.emit(s),
            on_audio_out=lambda b: self.signals.audio_out.emit(b),
            on_audio_clear=lambda: self.signals.audio_clear.emit(),
            on_user_text=lambda t: self.signals.user_text.emit(t),
            on_ai_text_delta=lambda d: self.signals.ai_delta.emit(d),
            on_ai_text_done=lambda t: self.signals.ai_done.emit(t),
            on_log=lambda m: self.signals.log_msg.emit(m),
        )
        # 将后勤/参谋产出的活跃软件与领域热词回传给 Realtime，提升专业术语/角色名同音语音识别精度
        self.planner_brain.set_realtime_context_callback(self.bridge.update_domain_context)
        self.planner_brain.set_debug_callback(lambda role, data: self.signals.debug_update.emit(role, data))
        # 不再启用 Realtime 旧图动态观察，避免会话旧帧污染 3.8-flash 视觉判断
        self.audio = AudioIOEngine(
            input_rate=self.cfg.input_sample_rate,
            output_rate=self.cfg.output_sample_rate,
            echo_guard=self.cfg.echo_guard_default,
            on_mic_pcm=self.bridge.push_mic_pcm,
        )
        self.orb = FloatingOrbWindow(
            echo_guard=self.cfg.echo_guard_default,
            planner_enabled=self.cfg.use_planner_brain,
        )
        self.overlay = DesktopAnnotationOverlay()
        self.debug_window = DebugInspectorWindow()
        self._active = False
        self._log_file = Path(__file__).resolve().parent / "logs" / "latest_session.log"
        self._log_lock = threading.Lock()
        try:
            self._log_file.parent.mkdir(parents=True, exist_ok=True)
            self._log_file.write_text(f"=== Shydive Session {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n", encoding="utf-8")
        except Exception:
            pass
        self._bind_signals()

    def _write_session_log(self, line: str) -> None:
        try:
            ts = time.strftime("%H:%M:%S")
            with self._log_lock:
                with self._log_file.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{ts}] {line}\n")
        except Exception:
            pass

    def _bind_signals(self) -> None:
        self.signals.state_changed.connect(self.orb.set_state)
        self.signals.log_msg.connect(self.orb.drawer.append_line)
        self.signals.log_msg.connect(self._write_session_log)
        self.signals.user_text.connect(lambda t: self.orb.drawer.append_line(f"[你] {t}"))
        self.signals.user_text.connect(lambda t: self._write_session_log(f"[你] {t}"))
        self.signals.ai_delta.connect(self.orb.drawer.append_ai_delta)
        self.signals.ai_done.connect(self.orb.drawer.finish_ai_line)
        self.signals.ai_done.connect(lambda t: self._write_session_log(f"[AI] {t}"))
        self.signals.audio_out.connect(self.audio.play_pcm24)
        self.signals.audio_clear.connect(self.audio.clear_playback)
        self.signals.click_ripple.connect(self.orb.trigger_click_ripple)
        self.signals.annotate_cmd.connect(self.overlay.apply_command)
        self.signals.debug_update.connect(self.debug_window.update_panel)
        self.signals.state_changed.connect(lambda st: self.debug_window.set_click_through(st == "acting"))

        self.audio.mic_level.connect(self.orb.set_mic_level)
        self.audio.audio_error.connect(lambda e: self.orb.drawer.append_line(f"[音频] {e}"))

        self.orb.toggle_session_requested.connect(self.toggle_session)
        self.orb.toggle_echo_guard_requested.connect(self.audio.set_echo_guard)
        self.orb.toggle_vision_requested.connect(self.bridge.set_vision_enabled)
        self.orb.toggle_planner_requested.connect(self.bridge.set_use_planner_brain)
        self.orb.toggle_pen_mode_requested.connect(self.overlay.set_interactive)
        self.orb.toggle_debug_window_requested.connect(self._toggle_debug_window)
        self.orb.clear_annotations_requested.connect(self.overlay.clear_annotations)
        self.overlay.interactive_changed.connect(self.orb.set_pen_mode_checked)
        self.debug_window.visibility_changed.connect(self.orb.set_debug_window_checked)
        self.orb.send_text_requested.connect(self._on_user_send_text)
        self.orb.quit_requested.connect(self.shutdown)

    def _toggle_debug_window(self, visible: bool) -> None:
        if visible:
            self.debug_window.show()
            self.debug_window.raise_()
        else:
            self.debug_window.hide()

    def start_ui(self) -> None:
        self.orb.show()
        self.debug_window.show()
        aff_orb = get_window_display_affinity(self.orb)
        aff_drw = get_window_display_affinity(self.orb.drawer)
        aff_ovl = get_window_display_affinity(self.overlay)
        aff_dbg = get_window_display_affinity(self.debug_window)
        ready_msg = (
            f"[系统] 已就绪：截屏后端={self.capturer.backend} "
            f"主屏={self.capturer.monitor.width}x{self.capturer.monitor.height} "
            f"| 防截屏隐身=0x{aff_orb:x}/0x{aff_drw:x}/0x{aff_ovl:x}/0x{aff_dbg:x} "
            f"| 日志={self._log_file.name}"
        )
        self.orb.drawer.append_line(ready_msg)
        self._write_session_log(ready_msg)

    def toggle_session(self) -> None:
        if self._active:
            self.stop_session()
        else:
            self.start_session()

    def start_session(self) -> None:
        if self._active:
            return
        try:
            self.screen_watcher.start()
            self.audio.start()
            self.bridge.start()
            self._active = True
        except Exception as exc:
            self.orb.drawer.append_line(f"[启动失败] {exc}")
            self.orb.set_state("error")

    def stop_session(self) -> None:
        self._active = False
        self.bridge.stop()
        self.audio.stop()
        self.screen_watcher.stop()
        self.orb.set_state("idle")

    def _on_user_send_text(self, text: str) -> None:
        if not self._active:
            self.start_session()
            QTimer.singleShot(900, lambda: self.bridge.send_user_text(text))
        else:
            self.bridge.send_user_text(text)

    def shutdown(self) -> None:
        self.stop_session()
        self.debug_window.close()
        self.overlay.close()
        self.orb.close()
        QApplication.quit()


def run_smoke_test() -> int:
    """无 GUI 窗口的全链路冒烟测试（dry_run 模式，不触发真实点击）。"""
    enable_dpi_awareness()
    cfg = load_config()
    capturer = ScreenCapturer()
    capture_mode = "live-desktop"
    try:
        low = capturer.capture_resized_jpeg(cfg.stream_width, cfg.stream_jpeg_quality)
        hd = capturer.capture_resized_jpeg(cfg.gui_width, cfg.gui_jpeg_quality)
    except Exception as exc:
        # 若当前会话处于锁屏/受限桌面，使用合成桌面图完成模型与通信全链路验证
        from PIL import Image, ImageDraw

        capture_mode = f"fallback-mock({exc})"
        mock_img = Image.new("RGB", (1920, 1080), (20, 26, 38))
        draw = ImageDraw.Draw(mock_img)
        draw.rectangle([40, 1020, 160, 1072], fill=(37, 99, 235))
        draw.text((78, 1038), "Start", fill=(255, 255, 255))
        draw.rectangle([820, 440, 1100, 560], fill=(220, 38, 38))
        draw.text((925, 492), "Confirm", fill=(255, 255, 255))
        capturer._grab_pil_image = lambda: mock_img  # type: ignore
        low = capturer.capture_resized_jpeg(cfg.stream_width, cfg.stream_jpeg_quality)
        hd = capturer.capture_resized_jpeg(cfg.gui_width, cfg.gui_jpeg_quality)

    print(
        f"[1/3] 截屏自检 OK ({capture_mode}): backend={capturer.backend} "
        f"monitor={capturer.monitor.width}x{capturer.monitor.height} "
        f"low={low.width}x{low.height}({len(low.jpeg_bytes)}B) "
        f"hd={hd.width}x{hd.height}({len(hd.jpeg_bytes)}B)"
    )

    timeline = TimelineStore()
    watcher = ScreenWatcher(capturer, timeline)
    injector = InputInjector()
    gui_agent = GuiAgent(cfg, capturer, injector, on_log=print)
    planner_brain = PlannerBrain(
        cfg, capturer, gui_agent, timeline=timeline, screen_watcher=watcher, on_log=print
    )
    timeline.append("user_utterance", "user_text", {"text": "找到当前屏幕右下角的时间或任务栏图标并点击"})
    res_brain = planner_brain.run_goal(
        goal="找到当前屏幕右下角的时间或任务栏图标并点击",
        max_steps=1,
        dry_run=True,
        epoch=timeline.bump_epoch("smoke_step2"),
    )
    print(f"[2/3] 1秒级单跳大脑(关思考直出) 自检 OK: {json.dumps(res_brain, ensure_ascii=False)}")

    # 3) Realtime 静默采集模式握手 + 文字指令写入时间轴 + 三层强协议执行闭环验证
    logs: list[str] = []
    done_results: list[str] = []

    original_run_goal = planner_brain.run_goal

    def dry_run_wrapper(*args, **kwargs):
        kwargs["dry_run"] = True
        return original_run_goal(*args, **kwargs)

    planner_brain.run_goal = dry_run_wrapper  # type: ignore

    bridge = RealtimeSessionBridge(
        config=cfg,
        capturer=capturer,
        gui_agent=gui_agent,
        planner_brain=planner_brain,
        timeline=timeline,
        screen_watcher=watcher,
        use_planner_brain=True,
        on_ai_text_done=lambda t: done_results.append(t),
        on_log=lambda m: logs.append(m),
    )
    bridge.start()
    try:
        time.sleep(1.5)
        bridge.send_user_text("请帮我点击一下屏幕上任意一个可见按钮或图标")
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if done_results:
                break
            time.sleep(0.2)
        ws_ok = any("session.updated" in x and "summary_mode=True" in x for x in logs)
        no_err = not any("ERROR" in x for x in logs)
        ok = bool(ws_ok and no_err and done_results)
    finally:
        bridge.stop()

    print(
        f"[3/3] 全双工语义门控Realtime+3.8-flash+Coach三层自检 {'OK' if ok else 'FAIL'}: "
        f"results={done_results} timeline_events={len(timeline.recent_events(50))} logs={logs}"
    )
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Shydive — OpenAI Skydive 桌面语音操控助手")
    parser.add_argument("--smoke-test", action="store_true", help="运行无窗口全链路冒烟测试（dry_run）")
    parser.add_argument("--auto-start", action="store_true", help="启动悬浮球后自动连接实时语音与看屏")
    args = parser.parse_args()

    if args.smoke_test:
        return run_smoke_test()

    enable_dpi_awareness()
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    svg_icon = Path(__file__).resolve().parent / "assets" / "shydive_icon.svg"
    if svg_icon.exists():
        app.setWindowIcon(QIcon(str(svg_icon)))

    controller = SkydiveAppController()
    controller.start_ui()
    if args.auto_start:
        QTimer.singleShot(300, controller.start_session)
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
