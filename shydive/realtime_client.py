# -*- coding: utf-8 -*-
"""qwen3.8-omni-flash-realtime 纯静默实时流感知器（不开语音与文字回复，仅输出 VAD 与 ASR 时间戳至 TimelineStore）。"""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import queue
import re
import threading
import time
from typing import Any, Callable, Optional

from PIL import Image
import websockets

from .config import SkydiveConfig
from .gui_agent import GuiAgent
from .os_context import get_cursor_info
from .screen_capture import ScreenCapturer, draw_cursor_indicator
from .timeline_bus import ScreenWatcher, TimelineStore

_TRAILING_CONJUNCTION_RE = re.compile(
    r"(然后|并且|而且|但是|还有|顺便|顺手|再把|再帮我|再给|接着|随后|另外|以及)[。，、！？….,!?]*$"
)


# 交给 qwen3.8-omni-flash-realtime 的极速语音整理提示词（不代答，专注听清与语义区分）
REALTIME_SUMMARY_PROMPT = """你是桌面代理的极速语音交互中枢（Talker），你看不见屏幕画面！绝不废话或代答，只输出一行极简 JSON：
你会随时收到【共享状态黑板】更新，仅用于理解“继续/刚才那个/不对”等承接上下文。请输出以下三种 JSON 之一：
1) {"t":"go","new":true|false,"u":"整理后的用户原话或半句片段"} — 绝大多数操作、提问、策略分析与纠偏一律输出！
   - 【忠实原话铁律】：只做去口吃/去语气词/顺畅语序，必须保留用户提到的具体对象/软件/游戏/模式名，严禁删主语，也严禁脑补或添加用户未说过的平台名/软件名/动作！
   - 【结合软件与领域热词精准听写】：若指令末尾附有【当前活跃软件与参谋领域热词】，遇到同音/近音误听的专业术语、角色名、功能名时，优先依据当前软件与热词纠正为准确专有名词。
   - new=true 表示开启全新任务；new=false 表示对当前任务的补充、纠偏、细化、质疑（如“没有调啊/不对/怎么没放”）或“开始/执行/继续”。
   - 一切操作、进度询问、屏幕提问、策略咨询一律输出 t="go" 交给看得见 1920 高清屏幕的视觉主机回答与执行！
2) {"t":"stop"} — 仅当用户明确叫停 AI 本身（如“停”“别动了”“停止任务”“取消”）。
3) {"t":"ignore"} — 严格仅限单字无意义语气词（如“嗯”“哦”“啊”）或明显属于旁边第三方对话、生活闲聊、自言自语吐槽，一律输出 {"t":"ignore"}，绝不可误发 t="go" 打断后台正在运行的任务！"""


REALTIME_VIDEO_SUMMARY_PROMPT = """你是桌面代理的极速音画融合中枢（Talker）。现在你能看到按需推送的桌面低清视频流（画面中的青色圆圈白色箭头尖端即用户实时鼠标位置），你只负责听清原话+捕捉画面/鼠标指向线索，**严禁代答、严禁输出像素坐标、严禁替操作主机做键鼠点击规划**！
只输出一行极简 JSON：
1) {"t":"go","new":true|false,"u":"整理后的用户原话或半句片段","cue":"<=28字可选实时画面/鼠标指向线索"}
   - 【忠实原话铁律】：只做去口吃/去语气词/顺畅语序，必须保留用户提到的具体对象/软件/游戏/模式名，严禁删主语，严禁脑补用户未说过的新任务或平台名！
   - 【音画融合纠偏（cue 仅在必要时填写）】：
     a) 优先结合屏幕文字与【当前活跃软件与领域热词】纠正语音同音误听；
     b) 当用户含模糊指代（“这个/它右边/鼠标指的/刚弹出来的”）或画面刚发生显著弹窗/切换变化时，在 `cue` 简明点破鼠标当前所指控件、相邻元素或刚发生的动态变化（<=28字）；指令本就清晰完整时 `cue` 留空 `""`！
   - new=true 表示开启全新任务；new=false 表示对当前任务的补充、纠偏、质疑或继续。一切提问、指认与操作全部输出 `t="go"` 交给 1920 高清视觉主机！
2) {"t":"stop"} — 仅当用户明确叫停 AI 本身（如“停”“别动了”“停止任务”“取消”）。
3) {"t":"ignore"} — 严格仅限单字无意义语气词（如“嗯”“哦”“啊”）或明显无关第三方闲聊吐槽，严禁误发 t="go"。"""


class RealtimeSessionBridge:
    """
    事件驱动解耦客户端：
    1) Realtime WebSocket 仅开启 modalities=['text'] + create_response=False，不生成任何语音或文字废话；
    2) 实时捕获 speech_started / speech_stopped / transcription.completed 并由本地单调时钟记录进 TimelineStore；
    3) 收到完整用户指令或手动输入文本后，立刻 bump_epoch() 抢占旧任务，异步派单给 PlannerBrain -> GuiAgent。
    """

    def __init__(
        self,
        config: SkydiveConfig,
        capturer: ScreenCapturer,
        gui_agent: GuiAgent,
        planner_brain: Any = None,
        timeline: Optional[TimelineStore] = None,
        screen_watcher: Optional[ScreenWatcher] = None,
        use_planner_brain: bool = True,
        on_state: Optional[Callable[[str], None]] = None,
        on_audio_out: Optional[Callable[[bytes], None]] = None,
        on_audio_clear: Optional[Callable[[], None]] = None,
        on_user_text: Optional[Callable[[str], None]] = None,
        on_ai_text_delta: Optional[Callable[[str], None]] = None,
        on_ai_text_done: Optional[Callable[[str], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._cfg = config
        self._capturer = capturer
        self._gui_agent = gui_agent
        self._planner_brain = planner_brain
        self._timeline = timeline or TimelineStore()
        self._screen_watcher = screen_watcher
        self._use_planner_brain = bool(use_planner_brain and planner_brain is not None)
        self._on_state = on_state
        self._on_audio_out = on_audio_out
        self._on_audio_clear = on_audio_clear
        self._on_user_text = on_user_text
        self._on_ai_text_delta = on_ai_text_delta
        self._on_ai_text_done = on_ai_text_done
        self._on_log = on_log

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ws = None
        self._out_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=160)
        self._vision_enabled = True
        self._audio_primed = False
        self._audio_sent_since_commit = False
        self._user_speaking = False
        self._last_change_mono = 0.0
        self._last_change_mad = 0.0
        self._last_speech_stop_mono = 0.0
        self._last_video_push_mono = 0.0
        self._last_pushed_seq = 0
        self._video_frames_in_session = 0
        self._session_rotate_requested = False
        self._video_kick_event: Optional[asyncio.Event] = None
        self._obs_lock = threading.Lock()
        self._obs_active = False
        self._response_active = False
        self._obs_done_event = threading.Event()
        self._obs_buffer: list[str] = []
        self._obs_result = ""
        # Realtime 双向黑板 + 轻语音播报状态
        self._intent_buffer: list[str] = []
        self._latest_transcript = ""
        self._intent_dispatched_for_turn = False
        self._final_running = False
        self._speaking_brief = False
        self._prefetched_frame: Any = None
        self._prefetched_ts: float = 0.0
        self._prefetch_lock = threading.Lock()
        self._last_dispatch_mono: float = 0.0
        self._last_dispatch_text: str = ""
        self._pending_tail_lock = threading.Lock()
        self._pending_tail_text: str = ""
        self._pending_tail_timer: Optional[threading.Timer] = None
        self._pending_tail_new: bool = False
        self._worker_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="brain-exec")
        self._task_lock = threading.Lock()
        self._last_task_future = None
        # 后勤/参谋领域热词动态注入 Realtime 上下文
        self._domain_lock = threading.Lock()
        self._domain_app_label: str = ""
        self._domain_context_text: str = ""
        self._domain_last_sent_mono: float = 0.0
        self._domain_pending_update: bool = False
        self._last_blackboard_digest: str = ""
        if self._screen_watcher is not None:
            self._screen_watcher.add_change_listener(self._on_watcher_changed)

    def _on_watcher_changed(self, _rf: Any, mad: float) -> None:
        thresh = float(getattr(self._cfg, "stream_change_mad_threshold", 6.0))
        if float(mad) < thresh:
            return
        self._last_change_mono = time.monotonic()
        self._last_change_mad = float(mad)
        loop = self._loop
        ev = self._video_kick_event
        if loop is not None and ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except Exception:
                pass

    def _emit_state(self, state: str) -> None:
        if self._on_state:
            try:
                self._on_state(state)
            except Exception:
                pass

    def _log(self, text: str) -> None:
        if self._on_log:
            try:
                self._on_log(text)
            except Exception:
                pass

    def set_vision_enabled(self, enabled: bool) -> None:
        self._vision_enabled = bool(enabled)
        self._log(f"屏幕监测参考已{'开启' if self._vision_enabled else '关闭'}")

    def set_use_planner_brain(self, enabled: bool) -> None:
        self._use_planner_brain = bool(enabled and self._planner_brain is not None)
        self._log(
            f"已切换为{'DeepSeek 视觉大脑模式' if self._use_planner_brain else '旧版双层直连模式（GUI-Plus）'}"
        )

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        while not self._out_queue.empty():
            try:
                self._out_queue.get_nowait()
            except queue.Empty:
                break
        self._thread = threading.Thread(target=self._thread_main, daemon=True, name="omni-silent-ingest")
        self._thread.start()

    def _cancel_pending_tail_timer(self, clear_text: bool = False) -> tuple[str, bool]:
        """线程安全取消句尾连词暂存定时器，按需取出并清空前缀文本。"""
        with self._pending_tail_lock:
            tmr = self._pending_tail_timer
            self._pending_tail_timer = None
            if tmr is not None:
                try:
                    tmr.cancel()
                except Exception:
                    pass
            if clear_text:
                txt = self._pending_tail_text
                is_new = self._pending_tail_new
                self._pending_tail_text = ""
                self._pending_tail_new = False
                return txt, is_new
            return self._pending_tail_text, self._pending_tail_new

    def stop(self) -> None:
        self._stop_event.set()
        self._audio_primed = False
        self._cancel_pending_tail_timer(clear_text=True)
        self._obs_done_event.set()
        self._timeline.bump_epoch("session_stopped")
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.5)
        self._emit_state("idle")

    def push_mic_pcm(self, pcm16_bytes: bytes) -> None:
        if self._stop_event.is_set() or not pcm16_bytes:
            return
        self._audio_sent_since_commit = True
        self._enqueue(
            {
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(pcm16_bytes).decode("ascii"),
            }
        )

    def send_user_text(self, text: str) -> None:
        """支持直接在抽屉面板输入文字指令，直接交由并行双脑执行。"""
        cleaned = text.strip()
        if not cleaned or self._stop_event.is_set():
            return
        if self._on_user_text:
            self._on_user_text(cleaned)
        self._timeline.append("user_utterance", "user_text", {"text": cleaned})
        self._dispatch_summary({"t": "go", "u": cleaned}, raw_transcript=cleaned)

    def _enqueue(self, event: dict[str, Any]) -> None:
        try:
            self._out_queue.put_nowait(event)
        except queue.Full:
            try:
                self._out_queue.get_nowait()
                self._out_queue.put_nowait(event)
            except Exception:
                pass

    def _prefetch_frame_async(self) -> None:
        """用户开口时后台静默预抓一帧 1280x720，说完后 0ms 复用降低首步延迟。"""
        def _grab() -> None:
            try:
                fr = self._capturer.capture_resized_jpeg(
                    target_width=self._cfg.planner_width,
                    quality=self._cfg.planner_jpeg_quality,
                )
                with self._prefetch_lock:
                    self._prefetched_frame = fr
                    self._prefetched_ts = time.monotonic()
            except Exception:
                pass

        threading.Thread(target=_grab, daemon=True, name="speech-prefetch").start()

    def _consume_prefetched_frame(self, max_age_sec: float = 2.5) -> Any:
        with self._prefetch_lock:
            fr = self._prefetched_frame
            ts = self._prefetched_ts
            self._prefetched_frame = None
            self._prefetched_ts = 0.0
        if fr is not None and (time.monotonic() - ts) <= max_age_sec:
            return fr
        return None

    @staticmethod
    def parse_realtime_summary(raw_text: str) -> Optional[dict[str, Any]]:
        """解析 Realtime 输出的极简 JSON：{"t":"go|reply|stop|ignore","u":"...","cue":"...","say":"..."}。"""
        s = (raw_text or "").strip()
        if not s:
            return None
        start = s.find("{")
        end = s.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            obj = json.loads(s[start : end + 1])
        except Exception:
            return None
        if not isinstance(obj, dict):
            return None
        t = str(obj.get("t") or obj.get("mode") or "").strip().lower()
        cue_val = str(obj.get("cue") or "").strip()[:48]
        if t in ("go", "reply", "stop", "ignore"):
            return {
                "t": t,
                "new": bool(obj.get("new", False)),
                "u": str(obj.get("u") or "").strip(),
                "cue": cue_val,
                "say": str(obj.get("say") or "").strip(),
            }
        if obj.get("emit") is False:
            return {"t": "ignore", "new": False, "u": "", "cue": "", "say": ""}
        u = str(obj.get("u") or "").strip()
        return {"t": "go", "new": bool(obj.get("new", False)), "u": u, "cue": cue_val, "say": ""} if u else None

    def _build_instructions(self) -> str:
        """构建实时会话指令；实验分支开启视频流时启用音画融合提示词，并附带后勤领域热词。"""
        use_video = bool(getattr(self._cfg, "realtime_video_stream", False) and self._vision_enabled)
        base_prompt = REALTIME_VIDEO_SUMMARY_PROMPT if use_video else REALTIME_SUMMARY_PROMPT
        with self._domain_lock:
            ctx = self._domain_context_text
        if not ctx:
            return base_prompt
        return (
            f"{base_prompt}\n\n"
            "【当前活跃软件与领域热词（仅用于同音专有名词纠偏，严禁据此脑补额外任务）】：\n"
            f"{ctx[:260]}"
        )

    def _build_session_config(self) -> dict[str, Any]:
        """统一构建 session.update 配置，确保动态更新 instructions 不丢失 VAD 与 modalities。"""
        return {
            "modalities": ["text"],
            "instructions": self._build_instructions(),
            "input_audio_format": "pcm16",
            "turn_detection": {
                "type": "server_vad",
                "threshold": 0.5,
                "prefix_padding_ms": 200,
                "silence_duration_ms": 380,
                "create_response": True,
                "interrupt_response": True,
            },
        }

    def _flush_pending_domain_context_if_ready(self) -> None:
        """若用户刚停止说话且有待推送的领域热词更新，立刻安全补发 session.update。"""
        if self._stop_event.is_set() or self._ws is None or self._user_speaking:
            return
        with self._domain_lock:
            if not self._domain_pending_update or not self._domain_context_text:
                return
            self._domain_pending_update = False
            self._domain_last_sent_mono = time.monotonic()
            app_lbl = self._domain_app_label
            ctx = self._domain_context_text
        self._enqueue({"type": "session.update", "session": self._build_session_config()})
        self._log(f"[Realtime语境同步(延迟补发)] app={app_lbl[:30]!r} len={len(ctx)} -> {ctx[:90]}")

    _GENERIC_APP_LABELS = frozenset({"", "system_desktop", "desktop", "桌面"})

    def update_domain_context(self, app_label: str, context_snippet: str) -> None:
        """接收后勤/参谋产出的活跃软件与领域热词，防抖后同步给 Realtime 提升同音词精度。"""
        clean_app = " ".join((app_label or "").split())[:40]
        clean_snip = " ".join((context_snippet or "").split())[:200]
        if not clean_app and not clean_snip:
            return
        now = time.monotonic()
        should_send = False
        deferred = False
        with self._domain_lock:
            if (
                clean_app.lower() in self._GENERIC_APP_LABELS
                and self._domain_app_label
                and self._domain_app_label.lower() not in self._GENERIC_APP_LABELS
            ):
                clean_app = self._domain_app_label
            ctx = f"当前软件/界面={clean_app or '桌面'} | {clean_snip}"[:256]
            if ctx == self._domain_context_text:
                return
            same_app = clean_app == self._domain_app_label
            if same_app and self._domain_last_sent_mono > 0.0 and (now - self._domain_last_sent_mono) < 3.0:
                self._domain_context_text = ctx
                self._domain_pending_update = True
                return
            self._domain_app_label = clean_app
            self._domain_context_text = ctx
            if self._stop_event.is_set() or self._ws is None:
                return
            if self._user_speaking:
                self._domain_pending_update = True
                deferred = True
            else:
                self._domain_pending_update = False
                self._domain_last_sent_mono = now
                should_send = True

        if deferred:
            self._log(f"[Realtime语境缓存] 用户说话中，稍后同步 app={clean_app[:30]!r}")
        elif should_send:
            self._enqueue({"type": "session.update", "session": self._build_session_config()})
            self._log(f"[Realtime语境同步] app={clean_app[:30]!r} len={len(ctx)} -> {ctx[:90]}")

    def sync_blackboard_to_realtime(self, digest: str) -> None:
        """将执行器写入的极简共享黑板状态静默同步到 Realtime 上下文（兼作重连防失忆回填备份）。"""
        if not digest:
            return
        self._last_blackboard_digest = digest
        if self._stop_event.is_set() or self._ws is None:
            return
        self._enqueue(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"【共享状态黑板更新】{digest}"}],
                },
            }
        )

    def speak_brief(self, text: str) -> None:
        """关键节点（完成/需扫码/黑板秒答）触发 <=15 字极简轻语音播报，用户一开口立刻打断。"""
        msg = (text or "").strip()
        if self._stop_event.is_set() or self._ws is None or self._user_speaking or not msg:
            return
        self._speaking_brief = True
        self._enqueue(
            {
                "type": "response.create",
                "response": {
                    "modalities": ["text", "audio"],
                    "voice": self._cfg.realtime_voice,
                    "instructions": f"请直接用自然简短的口语朗读这句话（不要加任何多余解释或JSON）：{msg[:36]}",
                },
            }
        )

    def _dispatch_summary(
        self,
        summary: dict[str, str],
        raw_transcript: str = "",
        _bypass_tail_hold: bool = False,
    ) -> None:
        """将 Realtime 整理后的确切指令派发给 DeepSeek，或通过共享黑板 300ms 直接秒答。"""
        t = str(summary.get("t") or "go").lower()
        u_text = (summary.get("u") or raw_transcript or "").strip()

        if t == "ignore":
            self._log(f"[Realtime总结] 忽略纯杂音={raw_transcript!r}")
            return

        if t == "reply":
            t = "go"
            u_text = (raw_transcript or u_text).strip()

        if t == "stop":
            self._cancel_pending_tail_timer(clear_text=True)
            epoch = self._timeline.bump_epoch("user_stop")
            self._last_dispatch_text = ""
            if self._planner_brain is not None and hasattr(self._planner_brain, "clear_active_goal"):
                self._planner_brain.clear_active_goal()
            digest = self._timeline.update_blackboard(status="stopped", last_result="用户已中止任务")
            self.sync_blackboard_to_realtime(digest)
            self._log(f"[Realtime总结] epoch={epoch} stop（已中止当前任务）")
            self._emit_state("listening")
            return

        if not u_text:
            return

        cue_txt = str(summary.get("cue") or "").strip()
        is_new_task = bool(summary.get("new", False))
        held_text, held_new = self._cancel_pending_tail_timer(clear_text=True)
        if held_text and held_text not in u_text and u_text not in held_text:
            u_text = f"{held_text} {u_text}"[:140]
            is_new_task = bool(is_new_task or held_new)
            self._log(f"[Realtime总结] 拼接连词前句 -> {u_text!r}")
        elif (
            not _bypass_tail_hold
            and not held_text
            and _TRAILING_CONJUNCTION_RE.search(u_text)
        ):
            def _flush_tail(
                held_u: str = u_text,
                held_is_new: bool = is_new_task,
                held_cue: str = cue_txt,
                held_raw: str = raw_transcript,
            ) -> None:
                with self._pending_tail_lock:
                    if self._pending_tail_text != held_u:
                        return
                    self._pending_tail_timer = None
                    self._pending_tail_text = ""
                    self._pending_tail_new = False
                if not self._stop_event.is_set():
                    self._dispatch_summary(
                        {"t": "go", "new": held_is_new, "u": held_u, "cue": held_cue},
                        raw_transcript=held_raw,
                        _bypass_tail_hold=True,
                    )

            with self._pending_tail_lock:
                self._pending_tail_text = u_text
                self._pending_tail_new = is_new_task
                tmr = threading.Timer(0.48, _flush_tail)
                tmr.daemon = True
                self._pending_tail_timer = tmr
                tmr.start()
            self._log(f"[Realtime总结] 检测到句尾连词({u_text!r})，缓冲 480ms 等待下半句...")
            return

        prefetched = self._consume_prefetched_frame(max_age_sec=2.5)
        cue_instruction = f"【Realtime视频流实时目击】：{cue_txt}" if cue_txt else ""
        now_mono = time.monotonic()
        if (
            not is_new_task
            and self._last_dispatch_text
            and (now_mono - self._last_dispatch_mono) < 5.5
            and u_text not in self._last_dispatch_text
        ):
            u_text = f"{self._last_dispatch_text}；{u_text}"[:120]
            self._log(f"[Realtime总结] 合并连续语音 -> {u_text!r}")

        self._last_dispatch_mono = now_mono
        self._last_dispatch_text = u_text
        epoch = self._timeline.bump_epoch(u_text)
        cue_log = f" cue={cue_txt!r}" if cue_txt else ""
        if is_new_task:
            if self._planner_brain is not None and hasattr(self._planner_brain, "clear_active_goal"):
                self._planner_brain.clear_active_goal()
            reset_digest = self._timeline.reset_blackboard(new_goal=u_text)
            self.sync_blackboard_to_realtime(reset_digest)
            self._log(f"[Realtime总结] epoch={epoch} 新任务(黑板已刷新) 确切指令={u_text!r}{cue_log}")
        else:
            self._log(f"[Realtime总结] epoch={epoch} 确切指令={u_text!r}{cue_log}")

        def _worker() -> None:
            self._final_running = True
            self._emit_state("acting")
            try:
                if self._use_planner_brain and self._planner_brain is not None:
                    res = self._planner_brain.run_goal(
                        goal=u_text,
                        instruction=cue_instruction,
                        max_steps=None,
                        dry_run=False,
                        cancel_check=lambda: self._stop_event.is_set() or not self._timeline.is_epoch_active(epoch),
                        epoch=epoch,
                        speculative=False,
                        prefetched_frame=prefetched,
                    )
                else:
                    res = self._gui_agent.run_instruction(
                        instruction=u_text,
                        max_steps=self._cfg.gui_max_steps_default,
                        dry_run=False,
                        cancel_check=lambda: self._stop_event.is_set() or not self._timeline.is_epoch_active(epoch),
                        goal=u_text,
                    )
                status = res.get("status", "")
                screen = res.get("current_screen") or ""
                state_desc = res.get("final_screen_state") or res.get("reason") or ""
                digest = self._timeline.update_blackboard(
                    goal=res.get("resolved_goal") or u_text,
                    status=status,
                    screen=screen,
                    last_result=state_desc,
                )
                self.sync_blackboard_to_realtime(digest)
                out_line = f"[{status}] 界面={screen} | {state_desc}".strip(" |")
                if self._on_ai_text_done and self._timeline.is_epoch_active(epoch):
                    self._on_ai_text_done(out_line)
                self._log(f"[任务结束] epoch={epoch} {out_line}")
                # 关键节点轻语音播报（需人工接管或有明确结果时简短播报 1 句）
                if self._timeline.is_epoch_active(epoch) and status == "need_user":
                    self.speak_brief(f"需要你接管一下，{state_desc[:20]}")
                elif self._timeline.is_epoch_active(epoch) and status == "success" and state_desc:
                    self.speak_brief(state_desc[:24])
            except Exception as exc:
                self._log(f"[任务异常] epoch={epoch} {exc}")
                if self._on_ai_text_done and self._timeline.is_epoch_active(epoch):
                    self._on_ai_text_done(f"[异常] {exc}")
            finally:
                if self._timeline.is_epoch_active(epoch):
                    self._final_running = False
                if not self._stop_event.is_set() and self._timeline.is_epoch_active(epoch):
                    self._emit_state("listening")

        with self._task_lock:
            self._last_task_future = self._worker_pool.submit(_worker)

    def _thread_main(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            while not self._stop_event.is_set():
                try:
                    self._loop.run_until_complete(self._run_ws_session())
                except Exception as exc:
                    if self._stop_event.is_set():
                        break
                    self._log(f"[Realtime] 会话断开({exc})，0.8s 后自动重连...")
                    self._emit_state("error")
                    time.sleep(0.8)
        finally:
            self._loop.close()
            self._loop = None

    async def _run_ws_session(self) -> None:
        self._emit_state("connecting")
        self._audio_primed = False
        self._ws = None
        self._video_frames_in_session = 0
        self._session_rotate_requested = False
        self._video_kick_event = asyncio.Event()
        headers = {"Authorization": f"Bearer {self._cfg.api_key}"}
        self._log(
            f"正在连接 qwen3.8-omni-flash-realtime（静默整理模式"
            f"{'+按需视频流' if self._cfg.realtime_video_stream else '：仅音频'}）..."
        )
        async with websockets.connect(
            self._cfg.realtime_ws_url,
            additional_headers=headers,
            ping_interval=20,
            ping_timeout=20,
            max_size=8 * 1024 * 1024,
        ) as ws:
            try:
                self._ws = ws
                created = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                self._log(f"[Realtime] {created.get('type')} model={created.get('session', {}).get('model')}")

                # 极速语音片段整理模式：550ms 自然换气断句防腰斩，平衡响应速度与长句完整度
                await ws.send(
                    json.dumps(
                        {
                            "type": "session.update",
                            "session": self._build_session_config(),
                        }
                    )
                )
                updated = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                self._log(
                    f"[Realtime] {updated.get('type')} summary_mode=True video_stream={self._cfg.realtime_video_stream} "
                    "vad=380ms modalities=['text']"
                )
                # 先音频后图像协议守卫（必须先发音频静音包并微等服务端落盘，再允许视频推流）
                silence_b64 = base64.b64encode(b"\x00" * 3200).decode("ascii")
                await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": silence_b64}))
                await asyncio.sleep(0.05)
                self._audio_sent_since_commit = True
                self._audio_primed = True
                # 会话滚动重连后立刻回填最近黑板状态与领域上下文，避免 45 帧轮换失忆
                if self._last_blackboard_digest:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.create",
                                "item": {
                                    "type": "message",
                                    "role": "user",
                                    "content": [
                                        {
                                            "type": "input_text",
                                            "text": f"【会话续接状态】{self._last_blackboard_digest}",
                                        }
                                    ],
                                },
                            }
                        )
                    )
                self._emit_state("listening")

                recv_task = asyncio.create_task(self._recv_loop(ws))
                send_task = asyncio.create_task(self._send_loop(ws))
                tasks = [recv_task, send_task]
                if self._cfg.realtime_video_stream:
                    tasks.append(asyncio.create_task(self._video_feeder_loop(ws)))
                done, pending = await asyncio.wait(
                    tasks,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending:
                    t.cancel()
                for t in done:
                    exc = t.exception()
                    if exc and not isinstance(exc, asyncio.CancelledError) and not self._session_rotate_requested:
                        raise exc
            finally:
                self._audio_sent_since_commit = False
                self._audio_primed = False
                self._ws = None

    def _capture_realtime_frame_b64(self, prefer_fresh_grab: bool = False) -> tuple[str, int]:
        """采集 <=640w 带高亮鼠标箭头的低清帧用于 Realtime 音画对齐（0ms 尽量复用环形帧）。"""
        raw_bytes = b""
        b64 = ""
        seq = 0
        monitor = None
        if not prefer_fresh_grab and self._screen_watcher is not None:
            latest = self._screen_watcher.get_replay_frames(max_frames=1)
            if latest:
                raw_bytes = latest[-1].jpeg_bytes
                b64 = latest[-1].jpeg_b64
                seq = int(latest[-1].seq)
        if not raw_bytes and self._capturer is not None:
            fr = self._capturer.capture_resized_jpeg(
                target_width=self._cfg.stream_width,
                quality=self._cfg.stream_jpeg_quality,
            )
            raw_bytes = fr.jpeg_bytes
            b64 = fr.jpeg_b64
            monitor = fr.monitor
        if raw_bytes:
            try:
                cur = get_cursor_info(monitor)
                marked_b64 = draw_cursor_indicator(raw_bytes, cur["norm"])
                if marked_b64:
                    b64 = marked_b64
            except Exception:
                pass
        return b64, seq

    async def _video_feeder_loop(self, ws) -> None:
        """Netcode 帧差+说话双重门控推流：静止期 0fps，说话/突变按需 1fps，推满上限于空闲无感重连。"""
        while not self._stop_event.is_set() and not self._session_rotate_requested:
            kick = self._video_kick_event
            if kick is not None:
                try:
                    await asyncio.wait_for(kick.wait(), timeout=0.25)
                except asyncio.TimeoutError:
                    pass
                kick.clear()
            else:
                await asyncio.sleep(0.25)

            if self._stop_event.is_set() or self._session_rotate_requested:
                break
            if not self._vision_enabled or not self._audio_primed:
                continue

            now = time.monotonic()
            # 推满会话上限且完全空闲时，无感重连刷新 Realtime 会话防图像上下文膨胀
            max_frames = max(15, int(getattr(self._cfg, "stream_max_frames_per_session", 45)))
            is_idle_clean = (
                not self._user_speaking
                and not self._final_running
                and not self._response_active
                and (now - self._last_speech_stop_mono) >= 8.0
                and (now - self._last_dispatch_mono) >= 8.0
            )
            if self._video_frames_in_session >= max_frames and is_idle_clean:
                self._session_rotate_requested = True
                self._log(
                    f"[Realtime:VideoStream] 已推送 {self._video_frames_in_session} 帧且进入空闲 -> 无感滚动刷新会话防膨胀"
                )
                try:
                    await ws.close()
                except Exception:
                    pass
                break

            speaking_window = self._user_speaking or (
                self._last_speech_stop_mono > 0.0 and (now - self._last_speech_stop_mono) <= 1.2
            )
            change_window = (
                not self._final_running
                and self._last_change_mono > 0.0
                and (now - self._last_change_mono) <= 2.0
                and self._last_change_mad >= float(getattr(self._cfg, "stream_change_mad_threshold", 12.0))
            )
            if not speaking_window and not change_window:
                # 静止桌面 0fps：零流量、零 Token！
                continue

            interval = 1.0 / max(0.5, float(self._cfg.stream_active_fps))
            if not speaking_window:
                # 非说话期画面突变只补推 1 帧并按环形帧 seq 去重，避免连续刷屏
                latest = self._screen_watcher.get_replay_frames(max_frames=1) if self._screen_watcher is not None else []
                if latest and int(latest[-1].seq) == self._last_pushed_seq:
                    continue
            if (now - self._last_video_push_mono) < interval:
                continue

            try:
                b64, seq = await asyncio.to_thread(self._capture_realtime_frame_b64, bool(speaking_window))
            except Exception:
                continue
            if b64 and len(b64) < 240_000:
                if not self._audio_sent_since_commit:
                    silence_b64 = base64.b64encode(b"\x00" * 3200).decode("ascii")
                    await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": silence_b64}))
                    self._audio_sent_since_commit = True
                    await asyncio.sleep(0.02)
                await ws.send(json.dumps({"type": "input_image_buffer.append", "image": b64}))
                self._last_video_push_mono = time.monotonic()
                if seq > 0:
                    self._last_pushed_seq = seq
                self._video_frames_in_session += 1
                if self._video_frames_in_session == 1 or self._video_frames_in_session % 10 == 0:
                    reason = "speaking" if speaking_window else f"mad={self._last_change_mad:.1f}"
                    kb = round(len(b64) * 3 / 4 / 1024, 1)
                    self._log(
                        f"[Realtime:VideoStream] pushed=#{self._video_frames_in_session} reason={reason} size={kb}KB"
                    )

    async def _send_loop(self, ws) -> None:
        while not self._stop_event.is_set():
            sent_any = False
            while not self._out_queue.empty():
                ev = self._out_queue.get_nowait()
                await ws.send(json.dumps(ev))
                sent_any = True
            if not sent_any:
                await asyncio.sleep(0.015)

    async def _recv_loop(self, ws) -> None:
        while not self._stop_event.is_set():
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=0.4)
            except asyncio.TimeoutError:
                continue
            ev = json.loads(raw)
            etype = ev.get("type", "")

            if etype == "input_audio_buffer.speech_started":
                self._user_speaking = True
                self._cancel_pending_tail_timer(clear_text=False)
                self._timeline.append("speech_started", "user")
                if self._video_kick_event is not None:
                    self._video_kick_event.set()
                if self._speaking_brief:
                    self._speaking_brief = False
                    if self._on_audio_clear:
                        self._on_audio_clear()
                    if self._response_active:
                        await ws.send(json.dumps({"type": "response.cancel"}))
                if self._obs_active:
                    self._obs_done_event.set()
                    if self._response_active:
                        await ws.send(json.dumps({"type": "response.cancel"}))
                if self._timeline.current_action_id() is None:
                    self._emit_state("listening")

            elif etype == "input_audio_buffer.speech_stopped":
                self._user_speaking = False
                self._last_speech_stop_mono = time.monotonic()
                self._prefetch_frame_async()
                self._timeline.append("speech_stopped", "user")
                self._flush_pending_domain_context_if_ready()

            elif etype == "response.created":
                self._response_active = True
                if not self._obs_active and not self._speaking_brief:
                    self._intent_buffer = []
                    self._intent_dispatched_for_turn = False

            elif etype == "response.audio.delta":
                b64_aud = ev.get("delta") or ""
                if b64_aud and self._on_audio_out and not self._user_speaking:
                    try:
                        self._on_audio_out(base64.b64decode(b64_aud))
                    except Exception:
                        pass

            elif etype in ("response.text.delta", "response.audio_transcript.delta", "response.output_text.delta"):
                delta = ev.get("delta") or ""
                if delta:
                    if self._obs_active:
                        self._obs_buffer.append(str(delta))
                    elif not self._speaking_brief:
                        self._intent_buffer.append(str(delta))

            elif etype == "input_audio_buffer.committed":
                self._audio_sent_since_commit = False

            elif etype in ("response.done", "response.cancelled"):
                self._response_active = False
                self._audio_sent_since_commit = False
                if self._speaking_brief:
                    self._speaking_brief = False
                elif self._obs_active:
                    self._obs_result = "".join(self._obs_buffer).strip()
                    self._obs_done_event.set()
                elif etype == "response.done" and not self._intent_dispatched_for_turn:
                    raw_intent = "".join(self._intent_buffer).strip()
                    parsed = self.parse_realtime_summary(raw_intent)
                    raw_tr = self._latest_transcript
                    self._latest_transcript = ""
                    self._intent_dispatched_for_turn = True
                    if parsed is not None:
                        self._dispatch_summary(parsed, raw_transcript=raw_tr)
                    elif raw_tr:
                        self._dispatch_summary({"t": "go", "u": raw_tr}, raw_transcript=raw_tr)
                self._flush_pending_domain_context_if_ready()

            elif etype == "conversation.item.input_audio_transcription.completed":
                transcript = (ev.get("transcript") or "").strip()
                if transcript:
                    self._latest_transcript = transcript
                    self._timeline.append("user_utterance", "user", {"text": transcript})
                    if self._on_user_text:
                        self._on_user_text(transcript)

            elif etype == "error":
                self._response_active = False
                err_obj = ev.get("error", ev)
                self._log(f"[Realtime ERROR] {json.dumps(err_obj, ensure_ascii=False)}")
                if self._obs_active:
                    self._obs_done_event.set()

