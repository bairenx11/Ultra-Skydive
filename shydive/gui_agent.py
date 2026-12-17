# -*- coding: utf-8 -*-
"""GUI-Plus-2026-02-26（关闭思考模式）视觉定位与桌面动作执行器。"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import time
from typing import Any, Callable, Optional

import requests

from .config import SkydiveConfig
from .input_injector import InputInjector
from .screen_capture import (
    MonitorRect,
    ScreenCapturer,
    compute_frame_diff,
    draw_click_marker,
    draw_visual_hint_box,
    is_frame_changed,
)
from .timeline_bus import ScreenWatcher, TimelineStore

COMPUTER_USE_SYSTEM_PROMPT = """# Tools
You may call one or more functions to assist with the user query.
You are provided with function signatures within <tools></tools> XML tags:
<tools>
{"type": "function", "function": {"name": "computer_use", "description": "Use a mouse and keyboard to interact with a computer, and take screenshots.\\n* This is an interface to a desktop GUI. You must click on visible icons, buttons, inputs, or menus to operate applications.\\n* The screen's resolution is 1000x1000.\\n* Make sure to click any buttons, links, icons, etc with the cursor tip in the center of the element. Don't click boxes on their edges unless asked.\\n* IMPORTANT RULE 1 (Foreground Modal Priority): Always inspect the CURRENT foreground UI first. If a central modal/dialog/login popup is already open on screen (especially if account/password fields are already filled), you MUST operate the controls inside that foreground popup directly — NEVER ignore the open popup to click a corner/header login button.\\n* IMPORTANT RULE 2 (Windows App Launch Rules): Desktop shortcut icons MUST use action='double_click' to open; taskbar icons use action='left_click'. To open the Windows Start Menu / 开始界面, you can directly use action='key', keys=['win'] (or left_click the Start icon). If a desktop icon is blocked or fails to open after clicking, press ['win'], type the app name, and press ['enter'].\\n* IMPORTANT RULE 3 (Focus Before Typing): When using action=type, always include the target input box's center coordinate (or click it first) so the cursor is focused inside the field; set clear_first=true when replacing existing text.\\n* IMPORTANT RULE 4 (Visual Crosshair Self-Correction): If an image shows a yellow crosshair marker from your previous step and the history says '画面无明显变化', verify with your own eyes whether your previous click landed slightly off-target or hit the wrong neighbor icon, and adjust the coordinate in the latest screenshot.\\n* IMPORTANT RULE 5 (Goal Verification & Handover): Only call terminate(status='success') after confirming the goal is achieved on the latest screenshot. If blocked by CAPTCHA, SMS verification, QR scan, or payment confirmation, immediately call terminate(status='need_user', reason='...').", "parameters": {"properties": {"action": {"description": "The action to perform.", "enum": ["key", "type", "mouse_move", "left_click", "left_click_drag", "right_click", "middle_click", "double_click", "triple_click", "scroll", "hscroll", "wait", "terminate"], "type": "string"}, "coordinate": {"description": "(x, y): Normalized coordinate in [0..1000] from left and top edges.", "type": "array"}, "start_coordinate": {"description": "Optional drag start (x, y) in [0..1000].", "type": "array"}, "keys": {"description": "Key names for action=key, e.g. ['ctrl', 'c'] or ['enter'] or ['win'].", "type": "array"}, "text": {"description": "Text string for action=type.", "type": "string"}, "clear_first": {"description": "Optional for action=type: select-all and clear existing text before typing.", "type": "boolean"}, "pixels": {"description": "Scroll amount for action=scroll/hscroll (positive up/right or negative down/left).", "type": "number"}, "time": {"description": "Seconds to wait for action=wait.", "type": "number"}, "status": {"description": "Status for action=terminate.", "enum": ["success", "failure", "need_user"], "type": "string"}, "reason": {"description": "Explanation for action=terminate.", "type": "string"}}, "required": ["action"], "type": "object"}}}
</tools>
First output THREE short Chinese lines BEFORE <tool_call> (keep each line concise):
当前界面：<15字以内说出你此刻在最新截图中看到的真实页面/弹窗名称>
目标状态：<已完成 / 进行中 / 界面不对>
意图：<20字以内说明你这一步要做什么>
Then output the function call within <tool_call></tool_call> XML tags:
<tool_call>
{"name": <function-name>, "arguments": <args-json-object>}
</tool_call>"""

COMPUTER_USE_FAST_SNIPER_PROMPT = """# Tools
<tools>
{"type": "function", "function": {"name": "computer_use", "description": "Locate and interact with desktop GUI elements accurately in [0..1000] normalized coordinates (cursor tip strictly centered on the target).", "parameters": {"properties": {"action": {"enum": ["key", "type", "mouse_move", "left_click", "left_click_drag", "right_click", "middle_click", "double_click", "triple_click", "scroll", "hscroll", "wait", "terminate"], "type": "string"}, "coordinate": {"description": "(x, y) in [0..1000].", "type": "array"}, "start_coordinate": {"description": "Optional drag start (x, y) in [0..1000].", "type": "array"}, "keys": {"type": "array"}, "text": {"type": "string"}, "clear_first": {"type": "boolean"}, "pixels": {"type": "number"}, "time": {"type": "number"}, "status": {"enum": ["success", "failure", "need_user"], "type": "string"}, "reason": {"type": "string"}}, "required": ["action"], "type": "object"}}}
</tools>
Output ONLY the <tool_call>...</tool_call> XML block directly with no explanation or extra lines:
<tool_call>
{"name": "computer_use", "arguments": <args-json-object>}
</tool_call>"""

_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
_CURRENT_SCREEN_RE = re.compile(r"^\s*当前界面[:：]\s*(.+)$", re.MULTILINE)
_GOAL_STATUS_RE = re.compile(r"^\s*目标状态[:：]\s*(.+)$", re.MULTILINE)
_INTENT_RE = re.compile(r"^\s*意图[:：]\s*(.+)$", re.MULTILINE)


@dataclass
class GuiStepRecord:
    """单步 GUI 定位与执行记录。"""

    step: int
    action: str
    norm_coordinate: Optional[list[float]] = None
    pixel_coordinate: Optional[list[int]] = None
    arguments: dict[str, Any] = field(default_factory=dict)
    latency_sec: float = 0.0
    reasoning_len: int = 0
    executed: bool = False
    raw_content: str = ""


class GuiAgent:
    """封装 gui-plus-2026-02-26 原生接口（enable_thinking=False）与本地键鼠执行闭环。"""

    def __init__(
        self,
        config: SkydiveConfig,
        capturer: ScreenCapturer,
        injector: InputInjector,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._cfg = config
        self._capturer = capturer
        self._injector = injector
        self._on_log = on_log
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {self._cfg.api_key}",
                "Content-Type": "application/json",
            }
        )

    def _log(self, msg: str) -> None:
        if self._on_log:
            try:
                self._on_log(msg)
            except Exception:
                pass

    @staticmethod
    def _extract_text_from_native_response(data: dict[str, Any]) -> tuple[str, int]:
        choices = data.get("output", {}).get("choices", [])
        if not choices:
            raise RuntimeError(f"gui-plus 返回缺少 choices: {data}")
        msg = choices[0].get("message", {})
        reasoning = msg.get("reasoning_content") or ""
        content = msg.get("content")
        if isinstance(content, list):
            parts = [str(item.get("text", "")) for item in content if isinstance(item, dict)]
            text = "\n".join(p for p in parts if p)
        else:
            text = str(content or "")
        return text.strip(), len(reasoning)

    @staticmethod
    def parse_tool_call(text: str) -> dict[str, Any]:
        """解析 <tool_call>{...}</tool_call> 或裸 JSON 中的 arguments。"""
        match = _TOOL_CALL_RE.search(text)
        raw_json = match.group(1) if match else text.strip()
        # 兼容模型偶尔输出 ```json 包裹
        if raw_json.startswith("```"):
            raw_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_json, flags=re.DOTALL).strip()
        obj = json.loads(raw_json)
        if "arguments" in obj and isinstance(obj["arguments"], dict):
            return obj["arguments"]
        if "arguments" in obj and isinstance(obj["arguments"], str):
            return json.loads(obj["arguments"])
        if "action" in obj:
            return obj
        raise ValueError(f"无法识别的 gui-plus 动作结构: {text}")

    @classmethod
    def parse_structured_output(cls, text: str) -> tuple[str, str, str, dict[str, Any]]:
        """解析三行自省（当前界面、目标状态、意图）及 <tool_call> 参数。"""
        m_scr = _CURRENT_SCREEN_RE.search(text)
        m_gst = _GOAL_STATUS_RE.search(text)
        m_int = _INTENT_RE.search(text)

        current_screen = m_scr.group(1).strip() if m_scr else ""
        goal_status = m_gst.group(1).strip() if m_gst else ""
        intent = m_int.group(1).strip() if m_int else ""
        if not intent:
            before = text.split("<tool_call>", 1)[0].strip()
            if before and not before.startswith("{"):
                intent = before.splitlines()[-1].strip()
        args = cls.parse_tool_call(text)
        return current_screen, goal_status, intent, args

    @classmethod
    def parse_intent_and_tool_call(cls, text: str) -> tuple[str, dict[str, Any]]:
        """向后兼容旧调用：返回 (intent, args)。"""
        _scr, _gst, intent, args = cls.parse_structured_output(text)
        return intent, args

    @staticmethod
    def norm_to_pixel(coord: list[Any], monitor: MonitorRect) -> tuple[int, int]:
        """将 [0..1000] 归一化坐标换算为主显示器物理像素坐标。"""
        nx = max(0.0, min(1000.0, float(coord[0])))
        ny = max(0.0, min(1000.0, float(coord[1])))
        px = monitor.left + int(round((nx / 1000.0) * max(1, monitor.width - 1)))
        py = monitor.top + int(round((ny / 1000.0) * max(1, monitor.height - 1)))
        return px, py

    def call_gui_plus(
        self,
        image_b64: str,
        instruction: str,
        prev_marked_b64: Optional[str] = None,
        fast_sniper: bool = False,
    ) -> tuple[dict[str, Any], float, int, str, str, str, str]:
        """通过 DashScope 原生多模态接口调用 gui-plus-2026-02-26（关闭思考模式，fast_sniper 跳过三行废话）。"""
        user_content: list[dict[str, Any]] = []
        if prev_marked_b64:
            user_content.extend(
                [
                    {"text": "图1（上一步落点标注，黄色十字圆圈为你上一步实际点击位置）："},
                    {"image": f"data:image/jpeg;base64,{prev_marked_b64}"},
                    {"text": "图2（当前最新桌面截图）："},
                ]
            )
        user_content.append({"image": f"data:image/jpeg;base64,{image_b64}"})
        user_content.append({"text": instruction})

        sys_prompt = COMPUTER_USE_FAST_SNIPER_PROMPT if fast_sniper else COMPUTER_USE_SYSTEM_PROMPT
        payload = {
            "model": self._cfg.gui_model,
            "input": {
                "messages": [
                    {"role": "system", "content": [{"text": sys_prompt}]},
                    {"role": "user", "content": user_content},
                ]
            },
            "parameters": {
                "enable_thinking": False,
                "result_format": "message",
            },
        }
        t0 = time.perf_counter()
        resp = self._session.post(
            self._cfg.gui_native_url,
            json=payload,
            timeout=self._cfg.gui_timeout_sec,
        )
        dt = time.perf_counter() - t0
        if resp.status_code != 200:
            raise RuntimeError(f"gui-plus HTTP {resp.status_code}: {resp.text[:400]}")
        data = resp.json()
        raw_text, reasoning_len = self._extract_text_from_native_response(data)
        current_screen, goal_status, intent, args = self.parse_structured_output(raw_text)
        return args, dt, reasoning_len, raw_text, intent, current_screen, goal_status

    def _execute_action(self, args: dict[str, Any], monitor: MonitorRect) -> Optional[list[int]]:
        action = str(args.get("action", "")).strip()
        coord = args.get("coordinate")
        px_pair: Optional[tuple[int, int]] = None
        if isinstance(coord, (list, tuple)) and len(coord) >= 2:
            px_pair = self.norm_to_pixel(list(coord), monitor)

        if action == "mouse_move" and px_pair:
            self._injector.move_to(*px_pair)
        elif action == "left_click":
            self._injector.click(*(px_pair or (None, None)), button="left", count=1)
        elif action == "right_click":
            self._injector.click(*(px_pair or (None, None)), button="right", count=1)
        elif action == "middle_click":
            self._injector.click(*(px_pair or (None, None)), button="middle", count=1)
        elif action == "double_click":
            self._injector.click(*(px_pair or (None, None)), button="left", count=2)
        elif action == "triple_click":
            self._injector.click(*(px_pair or (None, None)), button="left", count=3)
        elif action == "long_press":
            dur_ms = int(args.get("duration_ms") or 800)
            self._injector.long_press(*(px_pair or (None, None)), duration_ms=dur_ms, button="left")
        elif action == "left_click_drag" and px_pair:
            start_c = args.get("start_coordinate")
            start_px = (
                self.norm_to_pixel(list(start_c), monitor)
                if isinstance(start_c, (list, tuple)) and len(start_c) >= 2
                else None
            )
            if start_px is None:
                return None
            self._injector.drag_to(
                end_x=px_pair[0],
                end_y=px_pair[1],
                start_x=start_px[0],
                start_y=start_px[1],
            )
        elif action == "type":
            text = str(args.get("text", ""))
            clear_first = bool(args.get("clear_first", False))
            if px_pair:
                self._injector.click(*px_pair, button="left", count=1)
                time.sleep(0.15)
            if text:
                self._injector.type_text(text, prefer_clipboard=True, clear_first=clear_first)
        elif action == "key":
            keys = args.get("keys")
            if keys is None and args.get("text"):
                keys = args.get("text")
            if keys:
                self._injector.press_keys(keys)
        elif action in ("scroll", "hscroll"):
            pixels = int(args.get("pixels", -3))
            self._injector.scroll(
                pixels=pixels,
                horizontal=(action == "hscroll"),
                x=px_pair[0] if px_pair else None,
                y=px_pair[1] if px_pair else None,
            )
        elif action == "wait":
            sec = min(3.0, max(0.1, float(args.get("time", 0.5))))
            time.sleep(sec)
        elif action == "terminate":
            pass
        else:
            raise ValueError(f"未支持的 GUI 动作: {action} args={args}")

        return [px_pair[0], px_pair[1]] if px_pair else None

    def _wait_and_capture_after_action(
        self,
        before_frame,
        action: str,
        coord: Any,
    ) -> tuple[Any, dict[str, float], bool]:
        """两段式自适应等待与视觉 Diff：给应用启动/窗口弹出留够窗口，避免没等开出来就误判并连点。"""
        norm_c = list(coord) if isinstance(coord, (list, tuple)) else None
        if action == "double_click":
            first_wait, second_wait = 0.70, 1.10
        elif action in ("left_click", "key"):
            first_wait, second_wait = 0.50, 0.45
        else:
            first_wait, second_wait = self._cfg.gui_post_action_wait_sec, 0.0

        time.sleep(first_wait)
        next_frame = self._capturer.capture_resized_jpeg(
            target_width=self._cfg.gui_width,
            quality=self._cfg.gui_jpeg_quality,
        )
        diff_info = compute_frame_diff(before_frame.jpeg_bytes, next_frame.jpeg_bytes, norm_coord=norm_c)

        if second_wait > 0:
            # 哪怕只有轻微动画变化（0.25 <= global_mad < 1.2 或 0.6 <= local_mad < 2.0），也再多等让菜单/窗口稳妥展开，绝不抢点重试
            need_more = (
                diff_info["global_mad"] < 2.0
                if action == "double_click"
                else (
                    diff_info["global_mad"] < 1.2
                    or (0.25 <= diff_info["global_mad"] < 2.0)
                    or (0.6 <= diff_info["local_mad"] < 2.5)
                )
            )
            if need_more:
                time.sleep(second_wait + (0.2 if action != "double_click" else 0.0))
                next_frame = self._capturer.capture_resized_jpeg(
                    target_width=self._cfg.gui_width,
                    quality=self._cfg.gui_jpeg_quality,
                )
                diff_info = compute_frame_diff(before_frame.jpeg_bytes, next_frame.jpeg_bytes, norm_coord=norm_c)

        screen_changed = is_frame_changed(diff_info)
        return next_frame, diff_info, screen_changed

    @staticmethod
    def _build_step_prompt(
        goal_text: str,
        instruction: str,
        success_criteria: str,
        step_idx: int,
        steps_limit: int,
        history: list[dict[str, Any]],
    ) -> str:
        header = [
            f"【最终目标（全程牢记，不可偏离）】：{goal_text}",
            f"【期望到达的界面/完成判据】：{success_criteria or ('看到目标页面/功能已出现或任务完成')}",
            f"【当前进度】：第 {step_idx}/{steps_limit} 步",
        ]
        last_changed = bool(history and history[-1].get("screen_changed") is True)
        if last_changed:
            last_h = history[-1]
            lines = header + [
                f"【优先验收】上一步（第{last_h['step']}步）已执行 {last_h['action']}，屏幕画面已发生明显变化（global_mad={last_h.get('global_mad')}）！",
                "已执行轨迹（坐标均为 0..1000 归一化坐标）：",
            ]
            for h in history:
                lines.append(
                    f"- 第{h['step']}步: action={h['action']} norm_coord={h.get('norm_coordinate')}"
                    f"{' | 当时界面=' + repr(h['current_screen']) if h.get('current_screen') else ''}"
                    f"{' | 意图=' + repr(h['intent']) if h.get('intent') else ''}"
                    f" | 画面变化={'明显变化' if h.get('screen_changed') else '无明显变化'}(global={h.get('global_mad')})"
                )
            lines.append(
                "重要指令：先看清「当前界面」到底是什么、位置对不对！对照「最终目标」与「完成判据」，"
                "如果已经到达目标界面（例如开始菜单/目标软件窗口/登录态已弹出），必须立刻调用 "
                "terminate(status='success', reason='写清当前已到达的界面状态')，严禁对刚才的按钮或图标再点一次导致开关回退关掉！"
            )
            return "\n".join(lines)

        lines = list(header)
        if instruction and instruction != goal_text:
            lines.append(f"【当前操作线索】：{instruction}")
        lines.append(
            "视觉核对原则：先在 `当前界面：` 写清此刻真实看到的窗口/页面和前景状态（如居中弹窗已打开则必须优先操作弹窗），再对照最终目标决定唯一正确的下一步。"
        )

        if history:
            lines.append("已执行轨迹与画面变化反馈（坐标均为 0..1000 归一化坐标）：")
            for h in history:
                part = (
                    f"- 第{h['step']}步: action={h['action']}"
                    f" norm_coord={h.get('norm_coordinate')}"
                    f"{' | 当时界面=' + repr(h['current_screen']) if h.get('current_screen') else ''}"
                    f"{' | 意图=' + repr(h['intent']) if h.get('intent') else ''}"
                    f"{' text=' + repr(h['text']) if h.get('text') else ''}"
                    f" | 画面变化={'有变化' if h.get('screen_changed') else '无明显变化'}"
                    f"(global={h.get('global_mad')}, local={h.get('local_mad')})"
                )
                if h.get("warning"):
                    part += f" | 警告={h['warning']}"
                lines.append(part)
            lines.append(
                "纠偏要求：先对照图1黄色十字准星看清上一步是否点歪或点到相邻图标；若是桌面图标请改用 double_click，或按 ['win'] 搜索软件名并回车；如果当前截图已达成最终目标，请立刻调用 terminate(status='success')。"
            )
        return "\n".join(lines)

    def run_instruction(
        self,
        instruction: str = "",
        max_steps: Optional[int] = None,
        dry_run: bool = False,
        cancel_check: Optional[Callable[[], bool]] = None,
        goal: str = "",
        success_criteria: str = "",
    ) -> dict[str, Any]:
        """目标驱动 OODA 闭环：截高清图 -> gui-plus 决策 -> 注入执行 -> 前后帧 Diff 校验与纠偏。"""
        goal_text = (goal or instruction).strip()
        if not goal_text:
            return {"ok": False, "status": "failure", "reason": "缺少操作目标或指令", "steps": []}

        steps_limit = max(
            1,
            min(
                self._cfg.gui_max_steps_hard_limit,
                int(max_steps if max_steps is not None else self._cfg.gui_max_steps_default),
            ),
        )
        history: list[dict[str, Any]] = []
        last_action = ""
        final_status = "completed"
        final_reason = ""
        current_frame = None
        prev_marked_b64: Optional[str] = None

        last_current_screen = ""
        last_goal_status = ""

        for step_idx in range(1, steps_limit + 1):
            if cancel_check and cancel_check():
                return {"ok": False, "status": "cancelled", "cancelled": True, "steps": history}

            if current_frame is None:
                current_frame = self._capturer.capture_resized_jpeg(
                    target_width=self._cfg.gui_width,
                    quality=self._cfg.gui_jpeg_quality,
                )

            prompt = self._build_step_prompt(
                goal_text=goal_text,
                instruction=instruction.strip(),
                success_criteria=success_criteria.strip(),
                step_idx=step_idx,
                steps_limit=steps_limit,
                history=history,
            )

            args, dt, reasoning_len, _raw_text, intent, current_screen, goal_status = self.call_gui_plus(
                current_frame.jpeg_b64,
                prompt,
                prev_marked_b64=prev_marked_b64,
            )
            if current_screen:
                last_current_screen = current_screen
            if goal_status:
                last_goal_status = goal_status

            action = str(args.get("action", "")).strip()
            coord = args.get("coordinate")
            px_coord: Optional[list[int]] = None
            if isinstance(coord, (list, tuple)) and len(coord) >= 2:
                px_x, px_y = self.norm_to_pixel(list(coord), current_frame.monitor)
                px_coord = [px_x, px_y]

            # 目标状态直通终止：若模型自述目标“已完成”却忘记调 terminate 而附带多余点击，立刻拦截转为成功终止
            if action != "terminate" and goal_status and "已完成" in goal_status and history:
                final_status = "success"
                final_reason = f"{current_screen or '界面已更新'}（目标状态：{goal_status}）"
                history.append(
                    {
                        "step": step_idx,
                        "action": "terminate",
                        "current_screen": current_screen,
                        "goal_status": goal_status,
                        "intent": intent or "目标已达成，拦截多余点击",
                        "latency_sec": round(dt, 3),
                        "reasoning_len": reasoning_len,
                        "executed": False,
                        "status": "success",
                        "reason": final_reason,
                    }
                )
                self._log(f"[GUI-Plus] #{step_idx} 目标已完成直通终止: {final_reason}")
                break

            if action == "terminate":
                term_status = str(args.get("status", "success")).strip() or "success"
                final_status = term_status
                final_reason = str(args.get("reason", "")).strip() or current_screen or intent
                history.append(
                    {
                        "step": step_idx,
                        "action": action,
                        "current_screen": current_screen,
                        "goal_status": goal_status,
                        "intent": intent,
                        "latency_sec": round(dt, 3),
                        "reasoning_len": reasoning_len,
                        "executed": False,
                        "status": term_status,
                        "reason": final_reason,
                    }
                )
                self._log(
                    f"[GUI-Plus] #{step_idx} terminate({term_status}) "
                    f"[{current_screen or '-'}] {intent or final_reason}"
                )
                break

            # 防误连点硬保护：若上一步已触发明显界面变化，扩大至 60px 拦截对同一开关区域的重复点击（防止把刚点开的菜单/窗口又点关）
            if history and history[-1].get("executed") and history[-1].get("screen_changed") is True:
                prev_h = history[-1]
                prev_px = prev_h.get("pixel_coordinate")
                near_same_click = (
                    action in ("left_click", "double_click", "right_click")
                    and prev_h.get("action") in ("left_click", "double_click", "right_click")
                    and prev_px is not None
                    and px_coord is not None
                    and (abs(prev_px[0] - px_coord[0]) + abs(prev_px[1] - px_coord[1])) <= 60
                )
                same_win_toggle = (
                    action == "key"
                    and prev_h.get("action") == "key"
                    and str(args.get("keys")).lower() == str(prev_h.get("keys")).lower()
                    and "win" in str(args.get("keys")).lower()
                )
                if near_same_click or same_win_toggle:
                    final_status = "completed"
                    final_reason = (
                        f"上一步已使界面发生变化（当前：{current_screen or '界面已更新'}），"
                        f"已阻止对同一位置/按键({action})的二次重复点击，避免误关闭"
                    )
                    self._log(f"[GUI-Plus] 防回退拦截: {final_reason}")
                    break

            executed = False
            screen_changed: Optional[bool] = None
            diff_info: dict[str, float] = {}
            warning = ""
            next_frame = None

            if not dry_run:
                px_coord = self._execute_action(args, current_frame.monitor)
                executed = True
                next_frame, diff_info, screen_changed = self._wait_and_capture_after_action(
                    current_frame, action, coord
                )
                if action == "type" and not screen_changed:
                    warning = "疑似空输入：目标区域画面无变化，输入框可能未获得焦点"
                elif action in ("left_click", "double_click", "right_click") and not screen_changed:
                    warning = "点击后画面无明显变化，可能点偏或需双击桌面图标"

            # 仅在确实无变化且有坐标时生成黄圈旧图；一旦 screen_changed=True 绝不用旧图干扰下一步验收
            if not dry_run and screen_changed is False and isinstance(coord, (list, tuple)) and len(coord) >= 2:
                try:
                    prev_marked_b64 = draw_click_marker(current_frame.jpeg_bytes, list(coord), step_num=step_idx)
                except Exception:
                    prev_marked_b64 = None
            else:
                prev_marked_b64 = None

            rec = {
                "step": step_idx,
                "action": action,
                "current_screen": current_screen,
                "goal_status": goal_status,
                "intent": intent,
                "norm_coordinate": coord,
                "pixel_coordinate": px_coord,
                "text": args.get("text"),
                "keys": args.get("keys"),
                "pixels": args.get("pixels"),
                "latency_sec": round(dt, 3),
                "reasoning_len": reasoning_len,
                "executed": executed,
                "screen_changed": screen_changed,
                "global_mad": diff_info.get("global_mad"),
                "local_mad": diff_info.get("local_mad"),
                "warning": warning or None,
                "backend": current_frame.backend,
            }
            history.append(rec)
            last_action = action
            self._log(
                f"[GUI-Plus] #{step_idx} {action} coord={px_coord} "
                f"{('[' + current_screen + '] ') if current_screen else ''}"
                f"{('[' + intent + '] ') if intent else ''}"
                f"dt={dt:.2f}s changed={screen_changed} {warning}".strip()
            )

            # 连续两步同动作且近距离无视觉变化时熔断，避免空转与假成功
            if len(history) >= 2 and executed:
                prev, curr = history[-2], history[-1]
                if (
                    prev.get("executed")
                    and prev.get("action") == curr.get("action")
                    and prev.get("screen_changed") is False
                    and curr.get("screen_changed") is False
                ):
                    p1, p2 = prev.get("pixel_coordinate"), curr.get("pixel_coordinate")
                    same_spot = (p1 is None and p2 is None) or (
                        p1 is not None
                        and p2 is not None
                        and (abs(p1[0] - p2[0]) + abs(p1[1] - p2[1])) <= 25
                    )
                    if same_spot:
                        final_status = "stalled"
                        final_reason = f"连续两步执行 {action} 后画面均无变化，已自动停止以避免无效重复"
                        self._log(f"[GUI-Plus] 熔断停止: {final_reason}")
                        break

            current_frame = next_frame
        else:
            if steps_limit > 1:
                final_status = "max_steps_reached"
                final_reason = f"已执行满 {steps_limit} 步上限，仍未显式确认终止"

        overall_ok = final_status in ("success", "completed")
        final_screen_state = final_reason or last_current_screen or (history[-1].get("intent", "") if history else "")
        trace_summary = " -> ".join(
            f"#{h['step']} [{h.get('current_screen') or '未知界面'}] {h.get('intent') or h['action']}"
            f"({'有效' if h.get('screen_changed') else '无变化' if h.get('executed') else '结束'})"
            for h in history
        )
        return {
            "ok": overall_ok,
            "status": final_status,
            "reason": final_reason,
            "current_screen": last_current_screen,
            "goal_status": last_goal_status,
            "final_screen_state": final_screen_state,
            "goal": goal_text,
            "instruction": instruction,
            "dry_run": dry_run,
            "last_action": last_action,
            "trace_summary": trace_summary,
            "steps": history,
        }

    def execute_single_step(
        self,
        atomic_instruction: str,
        frame: Any = None,
        prev_marked_b64: Optional[str] = None,
        history_note: str = "",
        prev_step_record: Optional[dict[str, Any]] = None,
        dry_run: bool = False,
        step_idx: int = 1,
    ) -> dict[str, Any]:
        """专供 PlannerBrain 调用的单步原子定位与执行器（不做长规划，严格防回退）。"""
        if frame is None:
            frame = self._capturer.capture_resized_jpeg(
                target_width=self._cfg.gui_width,
                quality=self._cfg.gui_jpeg_quality,
            )

        prompt = f"请严格执行这一步单步原子操作：{atomic_instruction}"
        if history_note:
            prompt += f"\n辅助上下文：{history_note}"
        if prev_marked_b64:
            prompt += "\n注：图1黄色十字为你上一步实际落点且当时未引起画面变化，请在图2中修正落点或换用双击/快捷键。"

        args, dt, reasoning_len, _raw_text, intent, current_screen, goal_status = self.call_gui_plus(
            frame.jpeg_b64,
            prompt,
            prev_marked_b64=prev_marked_b64,
        )
        action = str(args.get("action", "")).strip()
        coord = args.get("coordinate")
        px_coord: Optional[list[int]] = None
        if isinstance(coord, (list, tuple)) and len(coord) >= 2:
            px_x, px_y = self.norm_to_pixel(list(coord), frame.monitor)
            px_coord = [px_x, px_y]

        if action == "terminate":
            rec = {
                "step": step_idx,
                "action": action,
                "current_screen": current_screen,
                "goal_status": goal_status,
                "intent": intent,
                "latency_sec": round(dt, 3),
                "reasoning_len": reasoning_len,
                "executed": False,
                "status": str(args.get("status", "success")),
                "reason": str(args.get("reason", "")).strip() or current_screen or intent,
            }
            return {
                "record": rec,
                "next_frame": frame,
                "next_prev_marked_b64": None,
                "blocked_toggle": False,
                "terminated": True,
            }

        # 60px 同位/同 win 键防回退硬拦截
        if (
            prev_step_record
            and prev_step_record.get("executed")
            and prev_step_record.get("screen_changed") is True
        ):
            prev_px = prev_step_record.get("pixel_coordinate")
            near_same_click = (
                action in ("left_click", "double_click", "right_click")
                and prev_step_record.get("action") in ("left_click", "double_click", "right_click")
                and prev_px is not None
                and px_coord is not None
                and (abs(prev_px[0] - px_coord[0]) + abs(prev_px[1] - px_coord[1])) <= 60
            )
            same_win_toggle = (
                action == "key"
                and prev_step_record.get("action") == "key"
                and str(args.get("keys")).lower() == str(prev_step_record.get("keys")).lower()
                and "win" in str(args.get("keys")).lower()
            )
            if near_same_click or same_win_toggle:
                rec = {
                    "step": step_idx,
                    "action": action,
                    "current_screen": current_screen,
                    "goal_status": goal_status,
                    "intent": intent,
                    "norm_coordinate": coord,
                    "pixel_coordinate": px_coord,
                    "latency_sec": round(dt, 3),
                    "executed": False,
                    "blocked_toggle": True,
                }
                self._log(f"[GUI-Plus] #{step_idx} 防回退拦截同一开关位置: {action} {px_coord}")
                return {
                    "record": rec,
                    "next_frame": frame,
                    "next_prev_marked_b64": None,
                    "blocked_toggle": True,
                    "terminated": False,
                }

        executed = False
        screen_changed: Optional[bool] = None
        diff_info: dict[str, float] = {}
        warning = ""
        next_frame = frame

        if not dry_run:
            px_coord = self._execute_action(args, frame.monitor)
            executed = True
            next_frame, diff_info, screen_changed = self._wait_and_capture_after_action(frame, action, coord)
            if action == "type" and not screen_changed:
                warning = "疑似空输入：目标区域画面无变化，输入框可能未获得焦点"
            elif action in ("left_click", "double_click", "right_click") and not screen_changed:
                warning = "点击后画面无明显变化，可能点偏或需双击桌面图标"

        next_prev_marked_b64: Optional[str] = None
        if not dry_run and screen_changed is False and isinstance(coord, (list, tuple)) and len(coord) >= 2:
            try:
                next_prev_marked_b64 = draw_click_marker(frame.jpeg_bytes, list(coord), step_num=step_idx)
            except Exception:
                next_prev_marked_b64 = None

        rec = {
            "step": step_idx,
            "action": action,
            "current_screen": current_screen,
            "goal_status": goal_status,
            "intent": intent,
            "norm_coordinate": coord,
            "pixel_coordinate": px_coord,
            "text": args.get("text"),
            "keys": args.get("keys"),
            "pixels": args.get("pixels"),
            "latency_sec": round(dt, 3),
            "reasoning_len": reasoning_len,
            "executed": executed,
            "screen_changed": screen_changed,
            "global_mad": diff_info.get("global_mad"),
            "local_mad": diff_info.get("local_mad"),
            "warning": warning or None,
            "backend": frame.backend,
        }
        self._log(
            f"[GUI-Plus] #{step_idx} {action} coord={px_coord} "
            f"{('[' + intent + '] ') if intent else ''}"
            f"dt={dt:.2f}s changed={screen_changed} {warning}".strip()
        )
        return {
            "record": rec,
            "next_frame": next_frame,
            "next_prev_marked_b64": next_prev_marked_b64,
            "blocked_toggle": False,
            "terminated": False,
        }

    @staticmethod
    def _normalize_op_type(op_type: str) -> str:
        raw = str(op_type or "").strip().lower()
        alias = {
            "click": "left_click",
            "single_click": "left_click",
            "key": "hotkey",
            "press": "hotkey",
            "hover": "mouse_move",
            "move": "mouse_move",
            "left_click_drag": "drag",
        }
        return alias.get(raw, raw)

    def execute_action_spec(
        self,
        action_spec: dict[str, Any],
        frame: Any = None,
        timeline: Optional[TimelineStore] = None,
        screen_watcher: Optional[ScreenWatcher] = None,
        epoch: Optional[int] = None,
        prev_marked_b64: Optional[str] = None,
        prev_step_record: Optional[dict[str, Any]] = None,
        dry_run: bool = False,
        step_idx: int = 1,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> dict[str, Any]:
        """强协议单步执行器：严格按 qwen3.8-flash 指定的 op_type 执行，hotkey/wait 跳过 GUI-Plus 本地秒出。"""
        if frame is None:
            frame = self._capturer.capture_resized_jpeg(
                target_width=self._cfg.gui_width,
                quality=self._cfg.gui_jpeg_quality,
            )

        op_type = self._normalize_op_type(action_spec.get("op_type", "left_click"))
        target_desc = str(action_spec.get("target_desc", "")).strip()
        gui_query = str(action_spec.get("gui_query", "")).strip()
        crop_bbox = action_spec.get("crop_bbox")
        use_crop = (
            op_type != "drag"
            and isinstance(crop_bbox, (list, tuple))
            and len(crop_bbox) == 4
            and not prev_marked_b64
        )
        infer_frame = frame
        if use_crop:
            try:
                infer_frame = self._capturer.capture_cropped_jpeg(
                    bbox_norm=crop_bbox,
                    pad_ratio=0.08,
                    max_width=1280,
                    quality=self._cfg.gui_jpeg_quality,
                )
            except Exception:
                infer_frame = frame
                use_crop = False

        visual_hint_bbox = action_spec.get("visual_hint_bbox")
        use_visual_hint = (
            not use_crop
            and isinstance(visual_hint_bbox, (list, tuple))
            and len(visual_hint_bbox) == 4
        )
        infer_b64 = infer_frame.jpeg_b64
        if use_visual_hint:
            try:
                infer_b64 = draw_visual_hint_box(infer_frame.jpeg_bytes, list(visual_hint_bbox))
            except Exception:
                use_visual_hint = False

        action_id = f"act_{epoch or 0}_{step_idx}_{int(time.monotonic() * 1000) % 100000}"

        # 1) 快路径：hotkey / wait 无需 GUI-Plus 视觉定位，直接本地毫秒执行
        dt = 0.0
        reasoning_len = 0
        intent = gui_query or target_desc or f"执行 {op_type}"
        current_screen = ""
        goal_status = ""
        args: dict[str, Any] = {}

        if op_type == "hotkey":
            keys = action_spec.get("keys") or []
            if isinstance(keys, str):
                keys = [keys]
            args = {"action": "key", "keys": list(keys)}
        elif op_type == "wait":
            sec = float(action_spec.get("duration_ms", 600)) / 1000.0
            args = {"action": "wait", "time": sec}
        else:
            # 2) 坐标定位路径：使用极简纯自然语言降噪句（绝不混入数字范围和冗余多步计划）
            if gui_query:
                loc_prompt = gui_query
            elif op_type == "auto":
                loc_prompt = (
                    f"请根据当前截图直接完成这一步操作：{target_desc}。\n"
                    f"注意：若涉及拖拽，请同时给出 start_coordinate（起点）与 coordinate（终点）；"
                    f"若涉及滚动，请给出目标区域 coordinate 和 pixels（正数向上/右，负数向下/左）。"
                )
            elif op_type == "drag":
                from_d = str(action_spec.get("from_desc", "")).strip()
                to_d = str(action_spec.get("to_desc", target_desc)).strip()
                if from_d:
                    loc_prompt = (
                        f"请定位拖拽操作所需的两个坐标：起点「{from_d}」填入 start_coordinate，"
                        f"终点「{to_d}」填入 coordinate，action 使用 left_click_drag。"
                    )
                else:
                    loc_prompt = (
                        f"请执行拖拽操作：{to_d}。必须使用 action='left_click_drag'，"
                        f"并在 start_coordinate 填入拖拽起点坐标、在 coordinate 填入拖拽终点坐标。"
                    )
            elif op_type == "type":
                txt = str(action_spec.get("text", ""))
                loc_prompt = (
                    f"请仅定位输入框位置：{target_desc or '目标输入框'}。action 使用 type，"
                    f"coordinate 填输入框中心坐标，text 填 {txt!r}。"
                )
            elif op_type == "scroll":
                direction = str(action_spec.get("direction", "")).lower()
                dir_hint = f"，方向={direction}" if direction else ""
                loc_prompt = (
                    f"请定位需要滚动的区域并执行滚动：{target_desc or '页面内容区'}{dir_hint}。"
                    f"action 使用 scroll（或 hscroll），coordinate 填区域中心，pixels 填滚动量（向下/左为负，向上/右为正）。"
                )
            else:
                loc_prompt = (
                    f"请精准定位以下目标元素的中心坐标：{target_desc}。"
                    f"action 建议 { 'left_click' if op_type == 'long_press' else op_type }。"
                )

            if use_visual_hint:
                loc_prompt += "\n注：图中已用细红框标出起点/目标所在大致区域，请精准定位红框内目标元素的中心坐标。"
            if prev_marked_b64:
                loc_prompt += "\n注：图1黄色十字为你上一步实际落点且当时未引起画面变化，请在图2中修正落点。"

            gui_args, dt, reasoning_len, _raw_text, g_intent, current_screen, goal_status = self.call_gui_plus(
                infer_b64,
                loc_prompt,
                prev_marked_b64=prev_marked_b64,
                fast_sniper=True,
            )
            intent = g_intent or intent
            if str(gui_args.get("action", "")).strip() == "terminate":
                rec = {
                    "step": step_idx,
                    "action": "terminate",
                    "op_type": op_type,
                    "current_screen": current_screen,
                    "goal_status": goal_status,
                    "intent": intent,
                    "latency_sec": round(dt, 3),
                    "reasoning_len": reasoning_len,
                    "executed": False,
                    "status": str(gui_args.get("status", "success")),
                    "reason": str(gui_args.get("reason", "")).strip() or current_screen or intent,
                }
                return {
                    "record": rec,
                    "next_frame": frame,
                    "next_prev_marked_b64": None,
                    "blocked_toggle": False,
                    "preempted": False,
                    "terminated": True,
                }

            # 强制将动作类型与参数对齐到强协议（当 op_type == "auto" 时完整保留 gui-plus 自主动作）
            args = dict(gui_args)
            if op_type == "auto":
                op_type = self._normalize_op_type(str(gui_args.get("action", "left_click")))
            elif op_type == "long_press":
                args["action"] = "long_press"
                args["duration_ms"] = int(action_spec.get("duration_ms") or 800)
            elif op_type == "drag":
                args["action"] = "left_click_drag"
            elif op_type == "type":
                args["action"] = "type"
                text_val = str(action_spec.get("text", gui_args.get("text", "")))
                if action_spec.get("press_enter") and not text_val.endswith("\n"):
                    text_val += "\n"
                args["text"] = text_val
                args["clear_first"] = bool(action_spec.get("clear_first", False))
            elif op_type == "scroll":
                direction = str(action_spec.get("direction", "")).lower()
                if direction:
                    amt = abs(int(action_spec.get("amount") or gui_args.get("pixels") or 4))
                    args["action"] = "hscroll" if direction in ("left", "right") else "scroll"
                    args["pixels"] = amt if direction in ("up", "right") else -amt
                else:
                    if str(gui_args.get("action", "")).strip() not in ("scroll", "hscroll"):
                        args["action"] = "scroll"
                    if "pixels" not in args:
                        args["pixels"] = -4
            elif op_type in ("left_click", "double_click", "right_click"):
                args["action"] = op_type

        exec_action = str(args.get("action", "")).strip()
        coord = args.get("coordinate")
        px_coord: Optional[list[int]] = None
        global_norm_coord: Optional[list[int]] = None
        if isinstance(coord, (list, tuple)) and len(coord) >= 2:
            # 注意：若走了局部裁切，使用 infer_frame.monitor 精确反算全屏物理像素！
            px_x, px_y = self.norm_to_pixel(list(coord), infer_frame.monitor)
            px_coord = [px_x, px_y]
            gx = int(round(((px_x - frame.monitor.left) / max(1, frame.monitor.width - 1)) * 1000.0))
            gy = int(round(((px_y - frame.monitor.top) / max(1, frame.monitor.height - 1)) * 1000.0))
            global_norm_coord = [max(0, min(1000, gx)), max(0, min(1000, gy))]

        start_c = args.get("start_coordinate")
        start_px_coord: Optional[list[int]] = None
        if isinstance(start_c, (list, tuple)) and len(start_c) >= 2:
            sx, sy = self.norm_to_pixel(list(start_c), infer_frame.monitor)
            start_px_coord = [sx, sy]

        # 60px 同位/同 win 键防回退硬拦截
        if (
            prev_step_record
            and prev_step_record.get("executed")
            and prev_step_record.get("screen_changed") is True
        ):
            prev_px = prev_step_record.get("pixel_coordinate")
            near_same_click = (
                exec_action in ("left_click", "double_click", "right_click", "long_press")
                and prev_step_record.get("action") in ("left_click", "double_click", "right_click", "long_press")
                and prev_px is not None
                and px_coord is not None
                and (abs(prev_px[0] - px_coord[0]) + abs(prev_px[1] - px_coord[1])) <= 60
            )
            same_win_toggle = (
                exec_action == "key"
                and prev_step_record.get("action") == "key"
                and str(args.get("keys")).lower() == str(prev_step_record.get("keys")).lower()
                and "win" in str(args.get("keys")).lower()
            )
            if near_same_click or same_win_toggle:
                rec = {
                    "step": step_idx,
                    "action": exec_action,
                    "op_type": op_type,
                    "current_screen": current_screen,
                    "goal_status": goal_status,
                    "intent": intent,
                    "norm_coordinate": coord,
                    "pixel_coordinate": px_coord,
                    "latency_sec": round(dt, 3),
                    "executed": False,
                    "blocked_toggle": True,
                }
                self._log(f"[Exec] #{step_idx} 防回退拦截同一开关位置: {exec_action} {px_coord}")
                return {
                    "record": rec,
                    "next_frame": frame,
                    "next_prev_marked_b64": None,
                    "blocked_toggle": True,
                    "preempted": False,
                    "terminated": False,
                }

        # 3) 抢占校验 + input_lock 键鼠注入 + WaitScreenSettle + 原子写 TimelineStore
        executed = False
        screen_changed: Optional[bool] = None
        diff_info: dict[str, float] = {}
        warning = ""
        next_frame = frame

        if not dry_run:
            if exec_action == "left_click_drag" and start_px_coord is None:
                warning = "拖拽缺少明确起点坐标，已拦截防止误触静音/误点"
                self._log(f"[Exec:{op_type}] #{step_idx} {warning}")
                rec = {
                    "step": step_idx,
                    "action_id": action_id,
                    "action": exec_action,
                    "op_type": op_type,
                    "current_screen": current_screen,
                    "goal_status": goal_status,
                    "intent": intent,
                    "norm_coordinate": global_norm_coord or coord,
                    "pixel_coordinate": px_coord,
                    "start_coordinate": None,
                    "start_pixel_coordinate": None,
                    "cropped": use_crop,
                    "crop_bbox": list(crop_bbox) if use_crop else None,
                    "latency_sec": round(dt, 3),
                    "reasoning_len": reasoning_len,
                    "executed": False,
                    "screen_changed": False,
                    "global_mad": 0.0,
                    "local_mad": 0.0,
                    "warning": warning,
                    "backend": frame.backend,
                }
                return {
                    "record": rec,
                    "next_frame": frame,
                    "next_prev_marked_b64": None,
                    "blocked_toggle": False,
                    "preempted": False,
                    "terminated": False,
                }

            lock_ctx = timeline.input_lock if timeline is not None else None
            if lock_ctx is not None:
                lock_ctx.acquire()
            try:
                if (timeline is not None and not timeline.is_epoch_active(epoch)) or (cancel_check and cancel_check()):
                    return {
                        "record": {"step": step_idx, "action": exec_action, "op_type": op_type, "executed": False, "preempted": True},
                        "next_frame": frame,
                        "next_prev_marked_b64": None,
                        "blocked_toggle": False,
                        "preempted": True,
                        "terminated": False,
                    }

                pre_seq = screen_watcher.current_frame_seq() if screen_watcher is not None else 0
                if timeline is not None:
                    timeline.begin_ai_action_window(action_id)
                    timeline.append(
                        "action_executed",
                        "ai_action",
                        {"action_id": action_id, "op_type": op_type, "coord": px_coord, "text": args.get("text"), "keys": args.get("keys")},
                    )

                px_coord = self._execute_action(args, infer_frame.monitor)
                executed = True
            finally:
                if lock_ctx is not None:
                    lock_ctx.release()

            # 释放键鼠锁后等待画面变化收敛（若启动了 ScreenWatcher 则用事件驱动防抖；否则用两段式自适应等待）
            try:
                if screen_watcher is not None and screen_watcher.current_frame_seq() > 0:
                    timeout_map = {"hotkey": 0.65, "wait": 0.25, "type": 0.70, "left_click": 1.1, "double_click": 1.8}
                    tmo = timeout_map.get(op_type, 1.0)
                    screen_watcher.wait_for_settle(pre_seq, timeout_sec=tmo, settle_sec=0.25, cancel_check=cancel_check)
                    next_frame = self._capturer.capture_resized_jpeg(
                        target_width=self._cfg.gui_width,
                        quality=self._cfg.gui_jpeg_quality,
                    )
                    diff_info = compute_frame_diff(frame.jpeg_bytes, next_frame.jpeg_bytes, norm_coord=global_norm_coord)
                    screen_changed = is_frame_changed(diff_info)
                else:
                    next_frame, diff_info, screen_changed = self._wait_and_capture_after_action(
                        frame, exec_action, global_norm_coord
                    )
            finally:
                if timeline is not None:
                    timeline.end_ai_action_window()
                    timeline.append(
                        "action_settled",
                        "ai_action",
                        {
                            "action_id": action_id,
                            "op_type": op_type,
                            "changed": screen_changed,
                            "global_mad": diff_info.get("global_mad"),
                        },
                    )

            if exec_action == "type" and not screen_changed:
                warning = "疑似空输入：目标区域画面无变化，输入框可能未获得焦点"
            elif exec_action in ("left_click", "double_click", "right_click", "long_press") and not screen_changed:
                warning = "点击后画面无明显变化，可能点偏或需双击桌面图标"

        next_prev_marked_b64: Optional[str] = None
        if not dry_run and screen_changed is False and global_norm_coord:
            try:
                next_prev_marked_b64 = draw_click_marker(frame.jpeg_bytes, global_norm_coord, step_num=step_idx)
            except Exception:
                next_prev_marked_b64 = None

        rec = {
            "step": step_idx,
            "action_id": action_id,
            "action": exec_action,
            "op_type": op_type,
            "current_screen": current_screen,
            "goal_status": goal_status,
            "intent": intent,
            "norm_coordinate": global_norm_coord or coord,
            "pixel_coordinate": px_coord,
            "start_coordinate": start_c,
            "start_pixel_coordinate": start_px_coord,
            "cropped": use_crop,
            "crop_bbox": list(crop_bbox) if use_crop else None,
            "text": args.get("text"),
            "keys": args.get("keys"),
            "duration_ms": args.get("duration_ms"),
            "pixels": args.get("pixels"),
            "latency_sec": round(dt, 3),
            "reasoning_len": reasoning_len,
            "executed": executed,
            "screen_changed": screen_changed,
            "global_mad": diff_info.get("global_mad"),
            "local_mad": diff_info.get("local_mad"),
            "warning": warning or None,
            "backend": frame.backend,
        }
        self._log(
            f"[Exec:{op_type}] #{step_idx} "
            f"{('start=' + str(start_px_coord) + ' -> ') if start_px_coord else ''}"
            f"coord={px_coord} "
            f"{('[' + intent + '] ') if intent else ''}"
            f"dt={dt:.2f}s changed={screen_changed} {warning}".strip()
        )
        return {
            "record": rec,
            "next_frame": next_frame,
            "next_prev_marked_b64": next_prev_marked_b64,
            "blocked_toggle": False,
            "preempted": False,
            "terminated": False,
        }
