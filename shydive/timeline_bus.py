# -*- coding: utf-8 -*-
"""本地权威事件时间轴与屏幕变化监测总线：消除并发竞态、旧帧与假变化阻塞。"""

from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass, field
import io
import threading
import time
from typing import Any, Callable, Optional

import numpy as np
from PIL import Image

from .os_context import get_foreground_window_info
from .screen_capture import ScreenCapturer


@dataclass
class TimelineEvent:
    """时间轴单条事件记录（单调毫秒/微秒时钟 + 墙上时间）。"""

    seq: int
    rel_ms: int
    wall_time: str
    event_type: str
    source: str
    payload: dict[str, Any] = field(default_factory=dict)
    rel_us: int = 0


@dataclass
class RingFrame:
    """内存环形帧缓冲条目，保存动作前/过程/稳态低清关键帧供动态过程分析与音视频推流。"""

    seq: int
    rel_ms: int
    jpeg_bytes: bytes
    jpeg_b64: str
    width: int
    height: int
    fg_exe: str = ""
    fg_title: str = ""
    rel_us: int = 0


class TimelineStore:
    """线程安全的事件时间轴存储，同时托管 task_epoch 抢占、input_lock 互斥与 AI 行为归因窗口。"""

    def __init__(self, maxlen: int = 200) -> None:
        self._t0_ns = time.monotonic_ns()
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self.input_lock = threading.Lock()
        self._events: deque[TimelineEvent] = deque(maxlen=maxlen)
        self._seq = 0
        self._epoch = 0
        self._active_action_id: Optional[str] = None
        self._listeners: list[Callable[[TimelineEvent], None]] = []

    def now_rel_us(self) -> int:
        return int((time.monotonic_ns() - self._t0_ns) // 1_000)

    def now_rel_ms(self) -> int:
        return int((time.monotonic_ns() - self._t0_ns) // 1_000_000)

    def add_listener(self, fn: Callable[[TimelineEvent], None]) -> None:
        with self._lock:
            self._listeners.append(fn)

    def append(
        self,
        event_type: str,
        source: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> TimelineEvent:
        with self._lock:
            self._seq += 1
            now_us = self.now_rel_us()
            ev = TimelineEvent(
                seq=self._seq,
                rel_ms=int(now_us // 1000),
                wall_time=time.strftime("%H:%M:%S"),
                event_type=event_type,
                source=source,
                payload=dict(payload or {}),
                rel_us=now_us,
            )
            self._events.append(ev)
            self._cond.notify_all()
            listeners = list(self._listeners)

        for fn in listeners:
            try:
                fn(ev)
            except Exception:
                pass
        return ev

    def bump_epoch(self, reason: str = "") -> int:
        with self._lock:
            self._epoch += 1
            ep = self._epoch
        self.append("epoch_bumped", "system", {"epoch": ep, "reason": reason})
        return ep

    def current_epoch(self) -> int:
        with self._lock:
            return self._epoch

    def is_epoch_active(self, epoch: Optional[int]) -> bool:
        if epoch is None:
            return True
        with self._lock:
            return self._epoch == epoch

    def begin_ai_action_window(self, action_id: str) -> None:
        with self._lock:
            self._active_action_id = action_id

    def end_ai_action_window(self) -> None:
        with self._lock:
            self._active_action_id = None

    def current_action_id(self) -> Optional[str]:
        with self._lock:
            return self._active_action_id

    def update_blackboard(
        self,
        goal: Optional[str] = None,
        status: Optional[str] = None,
        screen: Optional[str] = None,
        last_step: Optional[str] = None,
        last_result: Optional[str] = None,
    ) -> str:
        """TalkAct 极简共享状态黑板：供执行层与 Realtime 语音层双向同步，零阻塞共享进度。"""
        with self._lock:
            if not hasattr(self, "_blackboard"):
                self._blackboard = {
                    "goal": "",
                    "status": "idle",
                    "screen": "",
                    "last_step": "",
                    "last_result": "",
                    "updated_at": "",
                }
            if goal is not None:
                self._blackboard["goal"] = str(goal)[:60]
            if status is not None:
                self._blackboard["status"] = str(status)[:20]
            if screen is not None:
                self._blackboard["screen"] = str(screen)[:30]
            if last_step is not None:
                self._blackboard["last_step"] = str(last_step)[:60]
            if last_result is not None:
                self._blackboard["last_result"] = str(last_result)[:80]
            self._blackboard["updated_at"] = time.strftime("%H:%M:%S")
            b = dict(self._blackboard)
        return (
            f"目标={b['goal'] or '-'} | 状态={b['status']} | 界面={b['screen'] or '-'} "
            f"| 最近动作={b['last_step'] or '-'} | 结果={b['last_result'] or '-'}"
        )

    def reset_blackboard(self, new_goal: str = "") -> str:
        """新任务开启时清空/刷新共享黑板，只聚焦当下短任务的完整执行。"""
        with self._lock:
            self._blackboard = {
                "goal": str(new_goal or "")[:60],
                "status": "starting" if new_goal else "idle",
                "screen": "",
                "last_step": "",
                "last_result": "",
                "updated_at": time.strftime("%H:%M:%S"),
            }
            b = dict(self._blackboard)
        return f"【新任务·黑板已刷新】目标={b['goal'] or '-'} | 状态={b['status']}"

    def get_blackboard_digest(self) -> str:
        with self._lock:
            b = getattr(self, "_blackboard", None)
            if not b:
                return ""
            return (
                f"目标={b['goal'] or '-'} | 状态={b['status']} | 界面={b['screen'] or '-'} "
                f"| 最近动作={b['last_step'] or '-'} | 结果={b['last_result'] or '-'}"
            )

    def recent_events(self, limit: int = 12) -> list[TimelineEvent]:
        with self._lock:
            items = list(self._events)
        return items[-max(1, limit) :]

    def snapshot_text(self, limit: int = 12) -> str:
        items = self.recent_events(limit=limit)
        if not items:
            return "（暂无历史事件）"
        lines: list[str] = []
        for ev in items:
            brief = ""
            if ev.payload:
                parts = []
                for k in ("text", "op_type", "action_id", "frame_seq", "changed", "mad", "goal", "status", "reason"):
                    if k in ev.payload and ev.payload[k] not in (None, ""):
                        parts.append(f"{k}={ev.payload[k]}")
                brief = " ".join(parts)
            lines.append(f"t=+{ev.rel_ms}ms [{ev.wall_time}] ({ev.source}) {ev.event_type} {brief}".rstrip())
        return "\n".join(lines)


class ScreenWatcher:
    """后台独立屏幕变化监测线程：负责毫秒级记录屏幕变化时间戳与自增 frame_seq，支持 WaitScreenSettle。"""

    def __init__(
        self,
        capturer: ScreenCapturer,
        timeline: TimelineStore,
        poll_interval_sec: float = 0.25,
        change_mad_threshold: float = 1.5,
    ) -> None:
        self._capturer = capturer
        self._timeline = timeline
        self._poll_interval = max(0.10, float(poll_interval_sec))
        self._mad_threshold = float(change_mad_threshold)

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._frame_seq = 0
        self._last_thumb: Optional[np.ndarray] = None
        self._last_change_ms = 0
        self._last_change_us = 0
        self._last_mad = 0.0
        self._last_fg: tuple[str, str] = ("", "")
        self._last_ring_ts = 0.0
        self._ring: deque[RingFrame] = deque(maxlen=6)
        self._change_listeners: list[Callable[[RingFrame, float], None]] = []
        self._grab_error_logged = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="screen-watcher")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            self._cond.notify_all()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def current_frame_seq(self) -> int:
        with self._lock:
            return self._frame_seq

    def last_change_ms(self) -> int:
        with self._lock:
            return self._last_change_ms

    def last_change_us(self) -> int:
        with self._lock:
            return self._last_change_us

    def add_change_listener(self, fn: Callable[[RingFrame, float], None]) -> None:
        with self._lock:
            self._change_listeners.append(fn)

    def get_replay_frames(self, max_frames: int = 3) -> list[RingFrame]:
        """抽取最近的环形帧（如动作前 T-1、过程 T0、稳态 T+1），用于动态过程分析。"""
        with self._lock:
            items = list(self._ring)
        if not items or max_frames <= 0:
            return []
        if len(items) <= max_frames:
            return items
        if max_frames == 3:
            return [items[0], items[len(items) // 2], items[-1]]
        return items[-max_frames:]

    def push_snapshot(
        self,
        jpeg_bytes: bytes,
        width: int,
        height: int,
        fg_exe: str = "",
        fg_title: str = "",
    ) -> RingFrame:
        """手动或动作前后注入一帧到内存环形缓冲（缩至 <=640w 保底不超体积）。"""
        raw_bytes = jpeg_bytes
        w, h = width, height
        if w > 640:
            try:
                im = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
                nh = max(1, round(im.height * (640 / im.width)))
                im = im.resize((640, nh), Image.Resampling.BILINEAR)
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=62, optimize=True)
                raw_bytes = buf.getvalue()
                w, h = im.width, im.height
            except Exception:
                pass
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        with self._lock:
            self._frame_seq += 1
            now_us = self._timeline.now_rel_us()
            rf = RingFrame(
                seq=self._frame_seq,
                rel_ms=int(now_us // 1000),
                jpeg_bytes=raw_bytes,
                jpeg_b64=b64,
                width=w,
                height=h,
                fg_exe=fg_exe,
                fg_title=fg_title,
                rel_us=now_us,
            )
            self._ring.append(rf)
            self._last_ring_ts = time.monotonic()
            self._last_change_ms = rf.rel_ms
            self._last_change_us = now_us
            self._cond.notify_all()
            return rf

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                frame = self._capturer.capture_resized_jpeg(target_width=640, quality=60)
                self._grab_error_logged = False
                fg = get_foreground_window_info()
                fg_pair = (fg.get("exe", ""), fg.get("title", "")[:40])
                thumb = np.asarray(
                    Image.open(io.BytesIO(frame.jpeg_bytes)).convert("L").resize((96, 54)),
                    dtype=np.int16,
                )
                changed = False
                mad = 0.0
                now_mono = time.monotonic()
                emitted_rf: Optional[RingFrame] = None
                listeners: list[Callable[[RingFrame, float], None]] = []

                with self._lock:
                    fg_switched = (fg_pair != self._last_fg) and any(fg_pair)
                    if self._last_thumb is None:
                        self._last_thumb = thumb
                        self._last_fg = fg_pair
                        self._frame_seq += 1
                        now_us = self._timeline.now_rel_us()
                        emitted_rf = RingFrame(
                            seq=self._frame_seq,
                            rel_ms=int(now_us // 1000),
                            jpeg_bytes=frame.jpeg_bytes,
                            jpeg_b64=frame.jpeg_b64,
                            width=frame.width,
                            height=frame.height,
                            fg_exe=fg_pair[0],
                            fg_title=fg_pair[1],
                            rel_us=now_us,
                        )
                        self._ring.append(emitted_rf)
                        self._last_ring_ts = now_mono
                    else:
                        mad = float(np.mean(np.abs(thumb - self._last_thumb)))
                        if mad >= self._mad_threshold or fg_switched:
                            self._last_thumb = thumb
                            self._last_fg = fg_pair
                            self._frame_seq += 1
                            now_us = self._timeline.now_rel_us()
                            self._last_change_ms = int(now_us // 1000)
                            self._last_change_us = now_us
                            self._last_mad = round(mad, 2)
                            changed = True
                            emitted_rf = RingFrame(
                                seq=self._frame_seq,
                                rel_ms=self._last_change_ms,
                                jpeg_bytes=frame.jpeg_bytes,
                                jpeg_b64=frame.jpeg_b64,
                                width=frame.width,
                                height=frame.height,
                                fg_exe=fg_pair[0],
                                fg_title=fg_pair[1],
                                rel_us=now_us,
                            )
                            self._ring.append(emitted_rf)
                            self._last_ring_ts = now_mono
                            self._cond.notify_all()
                            listeners = list(self._change_listeners)
                        elif now_mono - self._last_ring_ts >= 1.0:
                            # 每 1s 保底刷新环形缓冲一帧，确保随时可取 T-1 基线帧
                            now_us = self._timeline.now_rel_us()
                            self._ring.append(
                                RingFrame(
                                    seq=self._frame_seq,
                                    rel_ms=int(now_us // 1000),
                                    jpeg_bytes=frame.jpeg_bytes,
                                    jpeg_b64=frame.jpeg_b64,
                                    width=frame.width,
                                    height=frame.height,
                                    fg_exe=fg_pair[0],
                                    fg_title=fg_pair[1],
                                    rel_us=now_us,
                                )
                            )
                            self._last_ring_ts = now_mono
                if changed and emitted_rf is not None:
                    act_id = self._timeline.current_action_id()
                    src = "ai_action" if act_id else "external_change"
                    self._timeline.append(
                        "screen_changed",
                        src,
                        {
                            "frame_seq": emitted_rf.seq,
                            "rel_us": emitted_rf.rel_us,
                            "mad": round(mad, 2),
                            "action_id": act_id,
                            "fg": fg_pair[0] or None,
                        },
                    )
                    for fn in listeners:
                        try:
                            fn(emitted_rf, mad)
                        except Exception:
                            pass
            except Exception:
                # 锁屏/无交互桌面会话时静默退避，避免异常刷屏
                if not self._grab_error_logged:
                    self._grab_error_logged = True
                self._stop_event.wait(1.0)
                continue
            self._stop_event.wait(self._poll_interval)

    def wait_for_settle(
        self,
        pre_frame_seq: int,
        timeout_sec: float = 1.2,
        settle_sec: float = 0.25,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> dict[str, Any]:
        """等待自 pre_frame_seq 之后的屏幕变化出现并稳定 settle_sec；超时或无变化正常返回，不死锁。"""
        deadline = time.monotonic() + max(0.1, float(timeout_sec))
        saw_change = False
        last_seen_seq = pre_frame_seq
        last_change_ts = 0.0

        while True:
            if self._stop_event.is_set() or (cancel_check and cancel_check()):
                return {"changed": saw_change, "frame_seq": last_seen_seq, "cancelled": True}

            now = time.monotonic()
            with self._lock:
                cur_seq = self._frame_seq
                if cur_seq > last_seen_seq:
                    last_seen_seq = cur_seq
                    saw_change = True
                    last_change_ts = now

            if saw_change and (now - last_change_ts >= settle_sec):
                return {"changed": True, "frame_seq": last_seen_seq, "settled": True}
            if now >= deadline:
                return {"changed": saw_change, "frame_seq": last_seen_seq, "settled": False}

            remain = min(0.08, max(0.01, deadline - now))
            with self._lock:
                self._cond.wait(timeout=remain)

    def wait_for_sudden_change(
        self,
        baseline_thumb: Optional[np.ndarray] = None,
        timeout_sec: float = 8.0,
        sudden_mad_threshold: float = 8.0,
        moderate_mad_threshold: float = 2.2,
        poll_interval_sec: float = 0.025,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> dict[str, Any]:
        """25ms 高频突变守望（无需后台线程）：剧烈突变 0ms 跳过防抖瞬间返回，等待期间 0 云端开销。"""
        base = baseline_thumb
        if base is None:
            try:
                base = self._capturer.capture_fast_luma_thumb()
            except Exception as exc:
                return {"changed": False, "sudden": False, "mad": 0.0, "error": str(exc)}

        deadline = time.perf_counter() + max(0.1, float(timeout_sec))
        poll = max(0.015, float(poll_interval_sec))
        while True:
            if self._stop_event.is_set() or (cancel_check and cancel_check()):
                return {"changed": False, "sudden": False, "mad": 0.0, "cancelled": True}

            try:
                cur = self._capturer.capture_fast_luma_thumb()
                mad = float(np.mean(np.abs(cur - base)))
                if mad >= sudden_mad_threshold:
                    return {
                        "changed": True,
                        "sudden": True,
                        "mad": round(mad, 2),
                        "detect_mono": time.perf_counter(),
                    }
                if mad >= moderate_mad_threshold:
                    time.sleep(0.10)
                    return {
                        "changed": True,
                        "sudden": False,
                        "mad": round(mad, 2),
                        "detect_mono": time.perf_counter(),
                    }
            except Exception:
                pass

            if time.perf_counter() >= deadline:
                return {"changed": False, "sudden": False, "mad": 0.0, "timeout": True}
            time.sleep(poll)
