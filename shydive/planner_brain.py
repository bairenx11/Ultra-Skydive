# -*- coding: utf-8 -*-
"""qwen3.8-flash（关思考）长任务记忆 + Prefix Cache 增量编排 + Coarse-to-Fine 局部裁切委派 gui-plus 引擎。"""

from __future__ import annotations

import base64
from collections import deque
import io
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Optional, Sequence

import numpy as np
from openai import OpenAI
from PIL import Image

from .coach_agent import normalize_app_key, should_wake_coach
from .config import SkydiveConfig
from .gui_agent import GuiAgent
from .input_injector import _set_clipboard_text
from .os_context import (
    format_os_context_line,
    get_cursor_info,
    get_foreground_window_info,
    is_foreground_game_process,
    launch_app_smart,
)
from .screen_capture import (
    ScreenCapturer,
    compute_frame_diff,
    draw_cursor_indicator,
    is_frame_changed,
)
from .state_machines import (
    LogisticsAdvisor,
    PlaybookFSM,
    TaskStateFSM,
    is_continuous_task,
)
from .timeline_bus import ScreenWatcher, TimelineStore
from .uia_context import format_uia_context_line

# 精简高密度单脑 System Prompt（聚焦视觉定位与 6 根黄金支柱，释放原生空间推理力）
FAST_PLANNER_SYSTEM_PROMPT = """你是 Shydive Windows 桌面全能执行主机，操控真实操作系统键鼠（CUA）。
结合当前高清截图、鼠标位置与历史上下文直觉决策：若语音只说到一半但已明确指向对象，先 `a="hover"` 悬停预备且 `gd=false`；话已完整则精准执行；纯闲聊感叹直接 `s="done"` 跳过（注：“没有呢/没放/没动/不对”是纠偏质疑，绝非闲聊）。

严格只输出单行紧凑 JSON（禁止 Markdown 代码块）：
1) 直接执行：
{"s":"go","think":"<=45字简明核对","g":"目标<=10字","gd":false,"scr":"界面<=10字","a":"click|dclick|rclick|lpress|hover|drag|type|hotkey|scroll|launch|volume|write_txt|copy_text","p":[x,y],"t":"目标<=10字"}
字段说明：
- seq 可选【确定性批处理】（最多6步，内置 <5ms 步间异常弹窗熔断）：仅用于确定性连贯动作（如点输入框+输入+回车）；探索未知入口或不可逆操作严禁打包！支持 `click|dclick|rclick|hover|lpress|drag|type|hotkey|scroll|wait`。
- drag 必填 "p":[x1,y1] 和 "p2":[x2,y2]；type 必填 "text"，可选 "enter":true,"clr":false（替换输入框旧词时直接填 "clr":true 一步清空重输）；hotkey 必填 "k":["win"]（指向性先带 "p":[x,y]）。
- scroll 必填 "p":[x,y],"dir":"down|up|left|right","n":3（常规翻页用 n=3~4，计数/定位精调用 n=1~2 防过冲震荡）；lpress 必填 "p":[x,y],"ms":150~2000。
- launch 必填 "app":"软件名"（内置 <5ms 优先前置唤醒已开窗口、未开再直启，目标软件不在当前前台时优先直接调用）；volume 填 "level":30 或 "dir":"up|down|mute","n":5。
- write_txt 必填 "file":"名.txt","text":"内容" 或 "use_memo":true；copy_text 必填 "text":"屏幕原文"（遇到禁用鼠标选区/右键无复制的客户端或图片文字，直接看图读出原文写入系统剪贴板一步到位）；memo 可选跨屏摘录。
- need_think 可选 bool（卡壳或复杂新局需下一拍轻思考时填 true）；call_logistics 可选 string|bool（不懂某功能/技巧时按需查【软件后勤官】）。

2) 目标达成/闲聊/纯提问回答：
{"s":"done","think":"<=15字验收","g":"目标","gd":true,"scr":"新界面<=10字","why":"简明结果<=15字"}

3) 桌面透明矢量画板（仅用户明确要求画画/圈出/标出/高亮/清除标注时使用；指认界面真实控件时严禁使用）：
{"s":"annotate","think":"<=15字","scr":"界面","mode":"once|follow","clear":true,"items":[...],"why":"已绘制XX"}
items 支持 custom_svg(p,size,svg_path 0..100)、pen(points)、circle(p,r)、rect(bbox)、arrow(p,p2)、rounded_highlight(p,what,text)。

4) 需人工接管或加载等待：
{"s":"need_user","scr":"界面","why":"原因"} 或 {"s":"wait","scr":"界面","why":"过场/战斗/加载中等待"}

核心铁律：
1. 【直呼 launch 切窗/启动 & 禁止盲猜任务栏】：目标软件不在当前前台时，直接优先调用 `a="launch"`（自动唤醒后台或直启），严禁盲猜任务栏 24px 小图标误点其他软件；切窗严禁关闭 `cmd / PowerShell / 终端`。
2. 【红白准星自校准 & 动态时间冻结】：每帧红白十字准星=上步真实落点，若上步未生效务必看准准星偏移方向立刻微调或换交互方式（右键/双击/拖拽/快捷键），严禁原地死磕超过2次！操作播放中的动态进度条时，**优先先暂停冻结时间**（点暂停或按空格）再点击/拖拽；遵循【软件后勤手册】真实分区与快捷键。
3. 【严谨验收 & 禁静态帧猜播放】：纯提问不乱操作，单次任务完成立刻 `s="done"`；涉及“播放/暂停”或“没放/没动”纠偏时，单张静图无法证明在播放，严禁直接猜“已在播放”，必须悬停或实操验证！"""

_ACTION_ALIAS = {
    "click": "left_click",
    "left_click": "left_click",
    "dclick": "double_click",
    "double_click": "double_click",
    "rclick": "right_click",
    "right_click": "right_click",
    "lpress": "long_press",
    "long_press": "long_press",
    "hover": "mouse_move",
    "move": "mouse_move",
    "mouse_move": "mouse_move",
    "drag": "drag",
    "type": "type",
    "hotkey": "hotkey",
    "key": "hotkey",
    "scroll": "scroll",
    "launch": "launch",
    "volume": "volume",
    "write_txt": "write_txt",
    "copy_text": "copy_text",
    "copy": "copy_text",
    "wait": "wait",
}

_OP_VERB_CN = {
    "left_click": "点击",
    "double_click": "双击",
    "right_click": "右键点击",
    "long_press": "点击",
    "scroll": "点击",
    "type": "点击",
    "drag": "拖动",
    "auto": "操作",
}


def _format_seq_summary(seq_list: list[Any]) -> str:
    """将 seq 批处理列表格式化为紧凑可读日志串，便于排查每步落地坐标。"""
    parts: list[str] = []
    for item in (seq_list or [])[:6]:
        if not isinstance(item, dict):
            continue
        op = str(item.get("a") or "click").strip().lower()
        p = item.get("p")
        p2 = item.get("p2")
        k = item.get("k") or item.get("keys")
        txt = item.get("text")
        if op == "drag" and isinstance(p, (list, tuple)) and len(p) >= 2 and isinstance(p2, (list, tuple)) and len(p2) >= 2:
            parts.append(f"drag([{int(round(p[0]))},{int(round(p[1]))}]->[{int(round(p2[0]))},{int(round(p2[1]))}])")
        elif isinstance(p, (list, tuple)) and len(p) >= 2:
            parts.append(f"{op}([{int(round(p[0]))},{int(round(p[1]))}])")
        elif k:
            parts.append(f"{op}({k})")
        elif txt is not None:
            parts.append(f"{op}({str(txt)[:10]!r})")
        else:
            parts.append(op)
    joined = "->".join(parts)
    return joined[:110]


def _is_reaction_goal(goal_text: str) -> bool:
    """识别红绿灯/变色抢点类高速反应任务。"""
    t = (goal_text or "").lower()
    return any(
        k in t
        for k in ("变绿", "反应", "benchmark", "立刻点", "马上点", "一变", "秒点", "抢点", "红变绿", "测试速度")
    )


def _is_game_goal(goal_text: str) -> bool:
    t = (goal_text or "").lower()
    if is_foreground_game_process():
        return True
    return any(
        k in t
        for k in (
            "跳一跳",
            "玩游戏",
            "玩一玩",
            "继续玩",
            "再玩一次",
            "再玩一下",
            "英雄联盟",
            "lol",
            "训练模式",
            "加里奥",
            "补兵",
            "小兵",
            "技能",
            "平a",
            "走位",
            "下路",
            "中路",
            "上路",
            "小地图",
            "买鞋",
            "对局",
            "云顶",
            "发条鸟",
            "霸天鸟",
            "试炼",
            "备战",
            "棋盘",
            "法球",
            "棋子",
            "羁绊",
            "阵容",
            "小小英雄",
        )
    )


def _is_fine_detail_goal(goal_text: str) -> bool:
    """精细数值/微调/动态播放状态切换跳过 FastExit，交由 1920 高清主机二次实眼验收。"""
    t = (goal_text or "").strip()
    return any(
        k in t
        for k in ("音量", "声音", "进度", "快进", "后退", "秒", "分", "点赞", "合成", "装备", "滑块", "%", "百分之", "播放", "暂停", "静音")
    )


_EARLY_S_GO_RE = re.compile(r'"s"\s*:\s*"go"')
_EARLY_A_CLICK_RE = re.compile(r'"a"\s*:\s*"(click|left_click|dclick|double_click)"')
_EARLY_P_RE = re.compile(r'"p"\s*:\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]')


def _extract_early_click(
    partial_text: str,
    max_x: float = 1920.0,
    max_y: float = 1080.0,
) -> Optional[tuple[str, list[float]]]:
    """流式早停抽取：仅当 s=go、a=click/dclick 且 p=[x,y] 右括号完整闭合时才提取，绝不在半截数字触发。"""
    if not _EARLY_S_GO_RE.search(partial_text):
        return None
    ma = _EARLY_A_CLICK_RE.search(partial_text)
    mp = _EARLY_P_RE.search(partial_text)
    if not ma or not mp:
        return None
    op_type = _ACTION_ALIAS.get(ma.group(1).lower(), "left_click")
    nx = max(0.0, min(float(max_x), float(mp.group(1))))
    ny = max(0.0, min(float(max_y), float(mp.group(2))))
    return op_type, [nx, ny]


def classify_route(goal_text: str) -> tuple[str, str, dict[str, Any]]:
    """统一入口：不再硬切分路由绕过 3.8-flash，全部交由 qwen3.8-flash 战略大脑统一接管与分发。"""
    return "fast_flash", "auto", {}


def build_clean_gui_query(op_type: str, where: str, what: str, fallback: str) -> str:
    """将大脑五要素降噪为 1 句干净的自然语言视觉定位句（绝不混入数字区间和 plan 废话）。"""
    verb = _OP_VERB_CN.get(op_type, "操作")
    w = (where or "").strip()
    t = (what or "").strip()
    if w and t:
        return f"{verb}{w}中的{t}"
    if t:
        return f"{verb}{t}"
    if w:
        return f"{verb}{w}"
    return fallback


class PlannerBrain:
    """qwen3.8-flash 增量多轮大脑（支持跨轮记忆 + Prefix Cache + Coarse-to-Fine 裁切委派 gui-plus）。"""

    def __init__(
        self,
        config: SkydiveConfig,
        capturer: ScreenCapturer,
        gui_agent: GuiAgent,
        timeline: Optional[TimelineStore] = None,
        screen_watcher: Optional[ScreenWatcher] = None,
        on_annotate: Optional[Callable[[dict[str, Any]], None]] = None,
        dynamic_observer: Optional[Callable[[str, list[Any]], str]] = None,
        coach_agent: Any = None,
        on_log: Optional[Callable[[str], None]] = None,
        on_debug_update: Optional[Callable[[str, dict[str, Any]], None]] = None,
    ) -> None:
        self._cfg = config
        self._capturer = capturer
        self._gui_agent = gui_agent
        self._timeline = timeline
        self._screen_watcher = screen_watcher
        self._on_annotate = on_annotate
        self._dynamic_observer = dynamic_observer
        self._coach_agent = coach_agent
        self._on_log = on_log
        self._on_debug_update = on_debug_update
        self._session_memory: deque[dict[str, str]] = deque(maxlen=6)
        self._last_focus_anchor: Optional[dict[str, Any]] = None
        self._active_goal: str = ""
        self._active_goal_done: bool = True
        self._task_fsm = TaskStateFSM(config=config, on_log=on_log)
        self._playbook_fsm = PlaybookFSM(config=config, on_log=on_log)
        self._logistics = (
            LogisticsAdvisor(config=config, on_log=on_log, on_debug_update=on_debug_update)
            if config.use_round_strategist
            else None
        )
        self._staff = None
        self._strategist = self._logistics
        self._client = OpenAI(
            api_key=self._cfg.api_key,
            base_url=self._cfg.dashscope_base_url,
            timeout=8.0,
            max_retries=2,
        )
        self._short_think_client = OpenAI(
            api_key=self._cfg.api_key,
            base_url=self._cfg.dashscope_base_url,
            timeout=9.0,
            max_retries=0,
        )
        self._realtime_context_cb: Optional[Callable[[str, str], None]] = None

    def set_realtime_context_callback(self, fn: Optional[Callable[[str, str], None]]) -> None:
        """将软件后勤提取的活跃软件与领域热词回传给 Realtime，提升同音专业词识别精度。"""
        self._realtime_context_cb = fn
        if self._logistics is not None:
            self._logistics.set_context_callback(fn)

    def set_debug_callback(self, fn: Optional[Callable[[str, dict[str, Any]], None]]) -> None:
        """注册双脑实时调试窗口回调 (role in {'fsm','logistics','host'}, payload)。"""
        self._on_debug_update = fn
        if self._logistics is not None:
            self._logistics.set_debug_callback(fn)

    def _emit_debug(self, role: str, payload: dict[str, Any]) -> None:
        if self._on_debug_update is not None:
            try:
                self._on_debug_update(role, payload)
            except Exception:
                pass

    @staticmethod
    def _frame_mean_luma(jpeg_bytes: bytes) -> float:
        """极速测算截屏平均亮度，用于识别过场黑屏过渡帧。"""
        try:
            with Image.open(io.BytesIO(jpeg_bytes)) as im:
                arr = np.asarray(im.resize((32, 18)).convert("L"), dtype=np.float32)
                return float(arr.mean())
        except Exception:
            return 128.0

    @staticmethod
    def _build_stage_summary(
        stage_idx: int,
        stage_records: list[dict[str, Any]],
        staff_stage: str = "",
    ) -> str:
        """把已结束阶段压缩为 1 行 <=110 字纯文本里程碑与踩坑教训，卸载全部旧图。"""
        if not stage_records:
            return ""
        s0 = stage_records[0].get("step", "?")
        s1 = stage_records[-1].get("step", s0)
        scr = ""
        for r in reversed(stage_records):
            if r.get("current_screen"):
                scr = str(r["current_screen"])
                break
        acts: list[str] = []
        fail_counts: dict[str, int] = {}
        for r in stage_records:
            ins = str(r.get("planner_instruction") or r.get("action") or "").strip()
            if ins:
                acts.append(ins[:20])
            if r.get("executed") and not r.get("screen_changed") and ins:
                fail_counts[ins] = fail_counts.get(ins, 0) + 1
        pitfalls = [f"{k}连续无变化(勿再重复)" for k, c in fail_counts.items() if c >= 2]
        act_str = "->".join(acts[-4:])
        tag = staff_stage or scr or f"阶段{stage_idx}"
        line = f"- 阶段#{stage_idx}({tag},#{s0}~#{s1}): {act_str}"
        if pitfalls:
            line += f" | 教训:{';'.join(pitfalls)}"
        return line[:110]

    @staticmethod
    def _rebuild_sawtooth_context(
        sys_prompt: str,
        anchor_text: str,
        stage_summaries: list[str],
    ) -> list[dict[str, Any]]:
        """重建锯齿形共享缓存窗口：[区1: System + 后勤锚点] + [区2: 历史阶段摘要]，清空旧图开启新一阶段 Append-Only。"""
        msgs: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        if anchor_text:
            msgs.append({"role": "user", "content": anchor_text})
            msgs.append({"role": "assistant", "content": '{"s":"anchor_ack"}'})
        if stage_summaries:
            hist_txt = "【历史阶段战果与踩坑教训（严禁重蹈无变化覆辙）】\n" + "\n".join(stage_summaries[-6:])
            msgs.append({"role": "user", "content": hist_txt})
            msgs.append({"role": "assistant", "content": '{"s":"history_ack"}'})
        return msgs

    @staticmethod
    def _compact_conv_messages(
        conv_messages: list[dict[str, Any]],
        keep_recent_turns: int = 2,
        keep_recent_images: int = 1,
    ) -> bool:
        """O(1) 定长工作窗压缩：永远只保留 System Prompt + 最近 N 轮短对话，且仅保留最新 1 帧高清图，防长任务上下文爆炸与视觉串帧。"""
        if len(conv_messages) <= 1:
            return False
        changed = False
        tail = conv_messages[1:]
        max_tail = max(2, int(keep_recent_turns) * 2)
        if len(tail) > max_tail:
            tail = tail[-max_tail:]
            while tail and tail[0].get("role") != "user":
                tail.pop(0)
            conv_messages[:] = [conv_messages[0]] + tail
            changed = True
        user_idxs = [i for i, m in enumerate(conv_messages) if m.get("role") == "user"]
        if len(user_idxs) > keep_recent_images:
            for idx in user_idxs[:-keep_recent_images]:
                content = conv_messages[idx].get("content")
                if isinstance(content, list):
                    new_content = []
                    img_replaced = False
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "image_url":
                            new_content.append({"type": "text", "text": "[旧帧略，进度见动态工作台]"})
                            img_replaced = True
                        else:
                            new_content.append(part)
                    if img_replaced:
                        conv_messages[idx]["content"] = new_content
                        changed = True
        return changed

    def clear_active_goal(self) -> None:
        self._active_goal = ""
        self._active_goal_done = True
        self._last_focus_anchor = None
        self._task_fsm.reset()
        if self._logistics is not None:
            self._logistics.clear()
        if self._coach_agent is not None and hasattr(self._coach_agent, "reset_session"):
            self._coach_agent.reset_session()

    def set_dynamic_observer(self, fn: Optional[Callable[[str, list[Any]], str]]) -> None:
        self._dynamic_observer = fn

    def _log(self, msg: str) -> None:
        if self._on_log:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def remember_task(self, goal: str, status: str, end_screen: str, reason: str) -> None:
        self._session_memory.append(
            {
                "goal": goal,
                "status": status,
                "screen": end_screen,
                "result": reason[:40],
            }
        )

    def _memory_text(self) -> str:
        lines: list[str] = []
        if self._session_memory:
            items = [
                f"- {m['goal']} => {m['status']}(界面:{m['screen']}, {m['result']})"
                for m in self._session_memory
            ]
            lines.append("最近会话记忆（承接上下文）：\n" + "\n".join(items))
        anc = self._last_focus_anchor
        if anc and (time.monotonic() - float(anc.get("ts", 0.0))) <= 120.0:
            lines.append(
                f"【上轮视觉焦点锚点】：{anc.get('label')} 位于像素 px={anc.get('coord')}（界面:{anc.get('screen')}）；"
                "若用户追问“它右边/左边/旁边/不是这个”，必须以该锚点及当前鼠标附近为基准核查，严禁跑到屏幕另一端！"
            )
        return "\n".join(lines)

    @staticmethod
    def _parse_json_reply(raw_text: str) -> dict[str, Any]:
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
        try:
            return json.loads(cleaned, strict=False)
        except Exception:
            m = re.search(r"\{.*\}", cleaned, re.DOTALL)
            if m:
                return json.loads(m.group(0), strict=False)
            raise ValueError(f"qwen3.8-flash 返回非 JSON 格式: {raw_text[:200]}")

    @staticmethod
    def _prune_old_images_in_messages(messages: list[dict[str, Any]], keep_last_images: int = 3) -> list[dict[str, Any]]:
        """保留 Append-Only 前缀的同时，若多轮图片过多则将极早期旧图替为占位符，避免超长图文延迟。"""
        img_msg_indices = [
            idx
            for idx, m in enumerate(messages)
            if m.get("role") == "user" and isinstance(m.get("content"), list)
        ]
        if len(img_msg_indices) <= keep_last_images:
            return messages

        drop_set = set(img_msg_indices[:-keep_last_images])
        pruned: list[dict[str, Any]] = []
        for idx, m in enumerate(messages):
            if idx in drop_set:
                texts = [c.get("text", "") for c in m["content"] if c.get("type") == "text"]
                pruned.append({"role": "user", "content": "[略去早期历史截图]\n" + "\n".join(texts)})
            else:
                pruned.append(m)
        return pruned

    def _call_flash_turn(
        self,
        messages: list[dict[str, Any]],
        short_think: bool = False,
    ) -> tuple[dict[str, Any], str, float, int]:
        """增量调用视觉主机；short_think=True 时开启带 80 字推理上限的快速深度思考，空正文自动无感降级兜底。"""
        req_msgs = self._prune_old_images_in_messages(messages, keep_last_images=6)
        t0 = time.perf_counter()
        raw = ""
        cached_tokens = 0
        if short_think:
            st_msgs = list(req_msgs)
            if st_msgs and st_msgs[-1].get("role") == "user":
                last_m = dict(st_msgs[-1])
                content = last_m.get("content")
                hint = (
                    "\n【轻度思考模式：内部推理严禁超过80字！迅速评估：1）当前操作为何未生效或最优具体动作是什么；"
                    "2）是否需要填 \"call_logistics\":\"具体板块名\" 让软件后勤官联网查询缺失技巧！"
                    "最终严格只输出单行合法 JSON 动作！】"
                )
                if isinstance(content, list):
                    new_parts = [dict(p) if isinstance(p, dict) else p for p in content]
                    if new_parts and isinstance(new_parts[-1], dict) and new_parts[-1].get("type") == "text":
                        new_parts[-1]["text"] = str(new_parts[-1].get("text") or "") + hint
                    else:
                        new_parts.append({"type": "text", "text": hint})
                    last_m["content"] = new_parts
                else:
                    last_m["content"] = str(content or "") + hint
                st_msgs[-1] = last_m
            try:
                st_kwargs: dict[str, Any] = {
                    "model": self._cfg.planner_model,
                    "messages": st_msgs,
                    "max_tokens": 2400,
                    "timeout": 3.2,
                    "extra_body": {"enable_thinking": True},
                }
                if "deepseek" in self._cfg.planner_model.lower():
                    st_kwargs["reasoning_effort"] = "low"
                elif "qwen" in self._cfg.planner_model.lower():
                    st_kwargs["extra_body"] = {"enable_thinking": True, "thinking_budget": 240}
                resp = self._short_think_client.chat.completions.create(**st_kwargs)
                raw = (resp.choices[0].message.content or "").strip() if resp.choices else ""
                if getattr(resp, "usage", None) and getattr(resp.usage, "prompt_tokens_details", None):
                    cached_tokens = int(getattr(resp.usage.prompt_tokens_details, "cached_tokens", 0) or 0)
            except Exception as exc:
                self._log(f"[ShortThink] 短思考超时/异常({exc})，自动 0.9s 降级关思考直出兜底")
                raw = ""
        else:
            resp = self._client.chat.completions.create(
                model=self._cfg.planner_model,
                messages=req_msgs,
                max_tokens=1200,
                response_format={"type": "json_object"},
                extra_body={"enable_thinking": False},
            )
            raw = (resp.choices[0].message.content or "").strip() if resp.choices else ""
            if getattr(resp, "usage", None) and getattr(resp.usage, "prompt_tokens_details", None):
                cached_tokens = int(getattr(resp.usage.prompt_tokens_details, "cached_tokens", 0) or 0)
        dt = time.perf_counter() - t0

        parsed: Optional[dict[str, Any]] = None
        if raw:
            try:
                parsed = self._parse_json_reply(raw)
            except Exception:
                parsed = None

        if short_think and not parsed:
            self._log("[ShortThink] 思考正文为空或非JSON，自动 0.9s 降级关思考直出兜底")
            t_fb = time.perf_counter()
            resp_fb = self._client.chat.completions.create(
                model=self._cfg.planner_model,
                messages=req_msgs,
                max_tokens=1200,
                response_format={"type": "json_object"},
                extra_body={"enable_thinking": False},
            )
            dt += time.perf_counter() - t_fb
            raw = (resp_fb.choices[0].message.content or "").strip() if resp_fb.choices else ""
            if getattr(resp_fb, "usage", None) and getattr(resp_fb.usage, "prompt_tokens_details", None):
                cached_tokens = int(getattr(resp_fb.usage.prompt_tokens_details, "cached_tokens", 0) or cached_tokens)
            try:
                parsed = self._parse_json_reply(raw)
            except Exception:
                parsed = None

        if parsed is None:
            self._log("[FastBrain] JSON 截断/格式异常，自动纠偏重试 1 次")
            t_rt = time.perf_counter()
            retry_msgs = list(req_msgs)
            retry_msgs.append(
                {
                    "role": "user",
                    "content": "上条输出被截断或含非法引号导致JSON解析失败。请严格输出单行合法JSON，text内不要含未转义英文双引号且精简在300字内。",
                }
            )
            resp_rt = self._client.chat.completions.create(
                model=self._cfg.planner_model,
                messages=retry_msgs,
                max_tokens=1400,
                response_format={"type": "json_object"},
                extra_body={"enable_thinking": False},
            )
            dt += time.perf_counter() - t_rt
            raw = (resp_rt.choices[0].message.content or "").strip() if resp_rt.choices else ""
            if getattr(resp_rt, "usage", None) and getattr(resp_rt.usage, "prompt_tokens_details", None):
                cached_tokens = int(getattr(resp_rt.usage.prompt_tokens_details, "cached_tokens", 0) or cached_tokens)
            parsed = self._parse_json_reply(raw)

        return parsed, raw, dt, cached_tokens

    def _call_flash_turn_stream(
        self,
        messages: list[dict[str, Any]],
        on_early_click: Optional[Callable[[str, list[float]], None]] = None,
    ) -> tuple[dict[str, Any], str, float, int, Optional[float]]:
        """流式早停版调用：一旦增量吐出完整的 s=go, a=click, p=[x,y]，立即回调落地点击不等尾包。"""
        req_msgs = self._prune_old_images_in_messages(messages, keep_last_images=6)
        t0 = time.perf_counter()
        stream = self._client.chat.completions.create(
            model=self._cfg.planner_model,
            messages=req_msgs,
            max_tokens=1200,
            response_format={"type": "json_object"},
            stream=True,
            stream_options={"include_usage": True},
            extra_body={"enable_thinking": False},
        )
        chunks: list[str] = []
        early_fired = False
        early_dt: Optional[float] = None
        cached_tokens = 0

        for chunk in stream:
            if getattr(chunk, "usage", None) and getattr(chunk.usage, "prompt_tokens_details", None):
                cached_tokens = int(getattr(chunk.usage.prompt_tokens_details, "cached_tokens", 0) or 0)
            choices = getattr(chunk, "choices", None) or []
            if choices:
                delta = getattr(choices[0], "delta", None)
                piece = getattr(delta, "content", None) if delta is not None else None
                if piece:
                    chunks.append(piece)
                    if on_early_click is not None and not early_fired:
                        extracted = _extract_early_click("".join(chunks))
                        if extracted is not None:
                            early_fired = True
                            early_dt = time.perf_counter() - t0
                            on_early_click(extracted[0], extracted[1])

        dt = time.perf_counter() - t0
        raw = "".join(chunks).strip()
        try:
            parsed = self._parse_json_reply(raw)
        except Exception:
            self._log("[FastBrain] 流式 JSON 截断/格式异常，自动纠偏重试 1 次")
            t_rt = time.perf_counter()
            retry_msgs = list(req_msgs)
            retry_msgs.append(
                {
                    "role": "user",
                    "content": "上条输出被截断或含非法引号导致JSON解析失败。请严格输出单行合法JSON，text内不要含未转义英文双引号且精简在300字内。",
                }
            )
            resp_rt = self._client.chat.completions.create(
                model=self._cfg.planner_model,
                messages=retry_msgs,
                max_tokens=1400,
                response_format={"type": "json_object"},
                extra_body={"enable_thinking": False},
            )
            dt += time.perf_counter() - t_rt
            raw = (resp_rt.choices[0].message.content or "").strip() if resp_rt.choices else ""
            if getattr(resp_rt, "usage", None) and getattr(resp_rt.usage, "prompt_tokens_details", None):
                cached_tokens = int(getattr(resp_rt.usage.prompt_tokens_details, "cached_tokens", 0) or cached_tokens)
            parsed = self._parse_json_reply(raw)
        return parsed, raw, dt, cached_tokens, early_dt

    def _coord_to_screen_px(self, coord: list[Any], frame) -> tuple[int, int]:
        """将模型输出的坐标（pixel 截图实际像素 或 norm 0..1000）精确映射为主屏物理像素。"""
        cx, cy = float(coord[0]), float(coord[1])
        if self._cfg.planner_coord_mode == "pixel":
            fw = max(1, int(frame.width))
            fh = max(1, int(frame.height))
            ix = max(0.0, min(float(fw - 1), cx))
            iy = max(0.0, min(float(fh - 1), cy))
            px = int(frame.monitor.left + round((ix / max(1, fw - 1)) * max(1, frame.monitor.width - 1)))
            py = int(frame.monitor.top + round((iy / max(1, fh - 1)) * max(1, frame.monitor.height - 1)))
            return px, py
        return GuiAgent.norm_to_pixel([cx, cy], frame.monitor)

    def _coord_to_norm(self, coord: list[Any], frame) -> list[float]:
        """将模型输出的坐标统一转为 0..1000 归一化坐标（用于 diff 与 gui-plus 兼容）。"""
        cx, cy = float(coord[0]), float(coord[1])
        if self._cfg.planner_coord_mode == "pixel":
            fw = max(1, int(frame.width))
            fh = max(1, int(frame.height))
            return [
                max(0.0, min(1000.0, (cx / max(1, fw - 1)) * 1000.0)),
                max(0.0, min(1000.0, (cy / max(1, fh - 1)) * 1000.0)),
            ]
        return [max(0.0, min(1000.0, cx)), max(0.0, min(1000.0, cy))]

    def _bbox_to_norm(self, bbox: Any, frame) -> Optional[list[float]]:
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            return None
        if self._cfg.planner_coord_mode == "pixel":
            p1 = self._coord_to_norm([bbox[0], bbox[1]], frame)
            p2 = self._coord_to_norm([bbox[2], bbox[3]], frame)
            return [p1[0], p1[1], p2[0], p2[1]]
        return [float(x) for x in bbox]

    def _now_rel_us(self) -> int:
        if self._timeline is not None:
            return self._timeline.now_rel_us()
        return int(time.monotonic_ns() // 1_000)

    def _execute_local_fast(
        self,
        op_type: str,
        step_json: dict[str, Any],
        frame,
        epoch: Optional[int],
        step_idx: int,
        cancel_check: Callable[[], bool],
        memo_items: Optional[list[str]] = None,
        smooth_ms: int = 0,
        fast_game_mode: bool = False,
        frame_ts_us: int = 0,
        plan_frame_seq: int = 0,
        allow_freshness_abort: bool = False,
        plan_fg_hwnd: int = 0,
    ) -> dict[str, Any]:
        """将主机单步或批处理指令转为物理键鼠注入，并执行 Frame-Freshness 校验与单调微秒级因果标记。"""
        injector = self._gui_agent._injector
        action_id = f"fast_{epoch or 0}_{step_idx}_{int(time.monotonic() * 1000) % 100000}"

        p = step_json.get("p")
        px_coord: Optional[list[int]] = None
        target_norm: Optional[list[float]] = None
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            px, py = self._coord_to_screen_px(list(p), frame)
            px_coord = [px, py]
            target_norm = self._coord_to_norm(list(p), frame)

        p2 = step_json.get("p2")
        px_coord2: Optional[list[int]] = None
        if isinstance(p2, (list, tuple)) and len(p2) >= 2:
            px2, py2 = self._coord_to_screen_px(list(p2), frame)
            px_coord2 = [px2, py2]

        seq_items = step_json.get("seq") or step_json.get("commands")
        has_coord_dep = bool(
            px_coord is not None
            or (isinstance(seq_items, list) and any(isinstance(s, dict) and s.get("p") is not None for s in seq_items))
        )

        lock_ctx = self._timeline.input_lock if self._timeline is not None else None
        if lock_ctx is not None:
            lock_ctx.acquire()
        action_warning = ""
        post_note = ""
        force_changed = False
        batch_count = 1
        cmd_start_us = 0
        cmd_end_us = 0
        stale_aborted = False
        stale_reason = ""
        live_fresh_frame = None
        live_fresh_ts_us = 0
        try:
            if (self._timeline is not None and not self._timeline.is_epoch_active(epoch)) or cancel_check():
                return {"executed": False, "preempted": True}

            # 物理化帧新鲜度校验（Frame-Freshness Guard）：优先按 Win32 前台窗口句柄 hwnd 切窗拦截，同窗内仅极端全屏剧变(>=22.0)才拦，彻底放行视频/直播/动画
            if allow_freshness_abort and has_coord_dep:
                live_hwnd = int(get_foreground_window_info().get("hwnd") or 0)
                if plan_fg_hwnd > 0 and live_hwnd > 0 and live_hwnd != plan_fg_hwnd:
                    live_fresh_frame = self._capturer.capture_resized_jpeg(target_width=frame.width, quality=75)
                    live_fresh_ts_us = self._now_rel_us()
                    stale_aborted = True
                    stale_reason = f"规划期间前台窗口切换(hwnd {plan_fg_hwnd}->{live_hwnd})"
                    if self._screen_watcher is not None:
                        self._screen_watcher.push_snapshot(
                            live_fresh_frame.jpeg_bytes, live_fresh_frame.width, live_fresh_frame.height
                        )
                elif (
                    self._screen_watcher is not None
                    and plan_frame_seq > 0
                    and self._screen_watcher.current_frame_seq() != plan_frame_seq
                ):
                    live_fresh_frame = self._capturer.capture_resized_jpeg(target_width=frame.width, quality=75)
                    live_fresh_ts_us = self._now_rel_us()
                    f_diff = compute_frame_diff(frame.jpeg_bytes, live_fresh_frame.jpeg_bytes, norm_coord=target_norm)
                    g_mad = float(f_diff.get("global_mad", 0.0) or 0.0)
                    l_mad = float(f_diff.get("local_mad", 0.0) or 0.0)
                    if g_mad >= 22.0:
                        stale_aborted = True
                        stale_reason = f"规划期间全屏异常剧变(g_mad={g_mad:.1f}, l_mad={l_mad:.1f})"
                        self._screen_watcher.push_snapshot(
                            live_fresh_frame.jpeg_bytes, live_fresh_frame.width, live_fresh_frame.height
                        )

            if stale_aborted:
                pass
            else:
                if self._screen_watcher is not None:
                    self._screen_watcher.push_snapshot(frame.jpeg_bytes, frame.width, frame.height)
                pre_seq = self._screen_watcher.current_frame_seq() if self._screen_watcher is not None else 0
                cmd_start_us = self._now_rel_us()
                if self._timeline is not None:
                    self._timeline.begin_ai_action_window(action_id)
                    self._timeline.append(
                        "action_executed",
                        "ai_action",
                        {
                            "action_id": action_id,
                            "op_type": op_type,
                            "coord": px_coord,
                            "frame_ts_us": frame_ts_us,
                            "cmd_start_us": cmd_start_us,
                            "text": step_json.get("text"),
                            "keys": step_json.get("k"),
                        },
                    )

                if isinstance(seq_items, list) and seq_items:
                    # 动作打包批处理（Batched Commands）+ Netcode <5ms 步间异常弹窗 Rollback 熔断
                    batch_items = [s for s in seq_items[:6] if isinstance(s, dict)]
                    seq_fg_init = get_foreground_window_info() if len(batch_items) > 1 else {}
                    seq_check_seq = (
                        self._screen_watcher.current_frame_seq()
                        if (self._screen_watcher is not None and len(batch_items) > 1)
                        else 0
                    )
                    seq_prev_ring_bytes = frame.jpeg_bytes
                    if self._screen_watcher is not None and len(batch_items) > 1:
                        _rf0 = self._screen_watcher.get_replay_frames(max_frames=1)
                        if _rf0:
                            seq_prev_ring_bytes = _rf0[-1].jpeg_bytes
                    executed_sub_count = 0
                    for idx_sub, sub in enumerate(batch_items):
                        if cancel_check():
                            break
                        sub_op = _ACTION_ALIAS.get(str(sub.get("a") or "click").strip().lower(), "left_click")
                        sub_p = sub.get("p")
                        sub_px: Optional[list[int]] = None
                        if isinstance(sub_p, (list, tuple)) and len(sub_p) >= 2:
                            spx, spy = self._coord_to_screen_px(list(sub_p), frame)
                            sub_px = [spx, spy]
                            px_coord = sub_px
                            target_norm = self._coord_to_norm(list(sub_p), frame)
                        if sub_op == "left_click":
                            injector.click(*(sub_px or (None, None)), button="left", count=1, smooth_ms=smooth_ms)
                        elif sub_op == "double_click":
                            injector.click(*(sub_px or (None, None)), button="left", count=2, smooth_ms=smooth_ms)
                        elif sub_op == "right_click":
                            injector.click(*(sub_px or (None, None)), button="right", count=1, smooth_ms=smooth_ms)
                        elif sub_op == "mouse_move" and sub_px:
                            injector.move_to(sub_px[0], sub_px[1], duration_ms=smooth_ms)
                        elif sub_op == "long_press":
                            injector.long_press(*(sub_px or (None, None)), duration_ms=int(sub.get("ms") or 500), button="left", smooth_ms=0)
                        elif sub_op == "drag":
                            sub_p2 = sub.get("p2")
                            if sub_px and isinstance(sub_p2, (list, tuple)) and len(sub_p2) >= 2:
                                epx, epy = self._coord_to_screen_px(list(sub_p2), frame)
                                injector.drag_to(epx, epy, start_x=sub_px[0], start_y=sub_px[1])
                        elif sub_op == "type":
                            stxt = str(sub.get("text") or "")
                            if bool(sub.get("enter", False)) and not stxt.endswith("\n"):
                                stxt += "\n"
                            if sub_px:
                                injector.click(sub_px[0], sub_px[1], button="left", count=1, smooth_ms=smooth_ms)
                                time.sleep(0.10)
                            if stxt:
                                injector.type_text(stxt, prefer_clipboard=True, clear_first=bool(sub.get("clr", False)))
                        elif sub_op == "hotkey":
                            if sub_px and not (sub_px[0] == 0 and sub_px[1] == 0):
                                injector.move_to(sub_px[0], sub_px[1], duration_ms=smooth_ms)
                                time.sleep(0.02)
                            skeys = sub.get("k") or sub.get("keys") or []
                            if skeys:
                                injector.press_keys(skeys)
                        elif sub_op == "scroll":
                            sdir = str(sub.get("dir", "down")).lower()
                            samt = abs(int(sub.get("n") or 5))
                            spixels = samt if sdir in ("up", "right") else -samt
                            injector.scroll(
                                pixels=spixels,
                                horizontal=(sdir in ("left", "right")),
                                x=sub_px[0] if sub_px else None,
                                y=sub_px[1] if sub_px else None,
                            )
                        elif sub_op == "wait":
                            time.sleep(min(1.5, max(0.04, float(sub.get("ms") or 180) / 1000.0)))
                        executed_sub_count += 1
                        time.sleep(0.03)
                        if (
                            idx_sub < len(batch_items) - 1
                            and sub_op not in ("wait", "hotkey", "launch")
                        ):
                            time.sleep(0.04)
                            rb_reason = ""
                            fg_mid = get_foreground_window_info()
                            init_exe = (seq_fg_init.get("exe") or "").strip().lower()
                            mid_exe = (fg_mid.get("exe") or "").strip().lower()
                            init_hwnd = int(seq_fg_init.get("hwnd") or 0)
                            mid_hwnd = int(fg_mid.get("hwnd") or 0)
                            mid_title = (fg_mid.get("title") or "").strip()
                            if init_exe and mid_exe and init_exe != mid_exe:
                                rb_reason = f"前台进程突变为{fg_mid.get('exe')}"
                            elif (
                                init_hwnd
                                and mid_hwnd
                                and init_hwnd != mid_hwnd
                                and any(
                                    k in mid_title.lower()
                                    for k in ("vip", "svip", "会员", "广告", "提示", "警告", "错误", "登录", "扫码", "确认", "弹窗")
                                )
                            ):
                                rb_reason = f"弹出异常窗口({mid_title[:20]})"
                            if (
                                not rb_reason
                                and self._screen_watcher is not None
                                and self._screen_watcher.current_frame_seq() > seq_check_seq
                            ):
                                _rf_mid = self._screen_watcher.get_replay_frames(max_frames=1)
                                if _rf_mid:
                                    rf_now = _rf_mid[-1]
                                    d_mid = compute_frame_diff(seq_prev_ring_bytes, rf_now.jpeg_bytes)
                                    g_mad_mid = float(d_mid.get("global_mad", 0.0) or 0.0)
                                    if g_mad_mid >= 22.0:
                                        rb_reason = f"全屏异常剧变(mad={g_mad_mid:.1f})"
                                    else:
                                        seq_prev_ring_bytes = rf_now.jpeg_bytes
                                        seq_check_seq = rf_now.seq
                            if rb_reason:
                                rem = len(batch_items) - executed_sub_count
                                action_warning = (
                                    f"Netcode步间熔断：第{executed_sub_count}/{len(batch_items)}步后"
                                    f"检测到{rb_reason}，已丢弃剩余{rem}步防止盲点"
                                )
                                self._log(f"[Netcode:Rollback] {action_warning}")
                                break
                    batch_count = max(1, executed_sub_count)
                    force_changed = True
                elif op_type == "left_click":
                    injector.click(*(px_coord or (None, None)), button="left", count=1, smooth_ms=smooth_ms)
                elif op_type == "double_click":
                    injector.click(*(px_coord or (None, None)), button="left", count=2, smooth_ms=smooth_ms)
                elif op_type == "right_click":
                    injector.click(*(px_coord or (None, None)), button="right", count=1, smooth_ms=smooth_ms)
                elif op_type == "long_press":
                    dur_ms = int(step_json.get("ms") or 800)
                    injector.long_press(*(px_coord or (None, None)), duration_ms=dur_ms, button="left", smooth_ms=0)
                elif op_type == "mouse_move":
                    if px_coord:
                        injector.move_to(px_coord[0], px_coord[1], duration_ms=smooth_ms)
                    else:
                        action_warning = "hover 缺少目标坐标 p"
                elif op_type == "drag":
                    if px_coord and px_coord2:
                        injector.drag_to(px_coord2[0], px_coord2[1], start_x=px_coord[0], start_y=px_coord[1])
                    else:
                        action_warning = "拖拽缺少完整起点 p 或终点 p2，已拦截防止误触静音"
                elif op_type == "launch":
                    app_name = str(step_json.get("app") or step_json.get("text") or step_json.get("t") or "").strip()
                    lres = launch_app_smart(app_name, dry_run=False)
                    if lres.get("launched"):
                        force_changed = True
                        time.sleep(0.85)
                    else:
                        action_warning = str(lres.get("reason") or "未找到本地快捷方式") + "，请改用 hotkey:['win'] 开始菜单搜索"
                elif op_type == "volume":
                    if step_json.get("level") is not None:
                        injector.set_volume_percent(int(step_json["level"]))
                    else:
                        v_dir = str(step_json.get("dir", "up"))
                        v_n = int(step_json.get("n") or 5)
                        injector.adjust_volume(direction=v_dir, steps=v_n)
                    force_changed = True
                elif op_type == "write_txt":
                    raw_name = str(step_json.get("file") or "skydive_notes.txt").strip()
                    safe_name = re.sub(r'[\\/:*?"<>|]+', "_", raw_name) or "skydive_notes.txt"
                    if not safe_name.lower().endswith(".txt"):
                        safe_name += ".txt"
                    use_memo = bool(step_json.get("use_memo", False))
                    body = str(step_json.get("text") or "").strip()
                    if (use_memo or not body) and memo_items:
                        body = "\n".join(memo_items)
                    if not body:
                        action_warning = "write_txt 内容为空，请先收集资料到 memo 或提供 text"
                    else:
                        desktop_dir = Path(os.path.expanduser("~")) / "Desktop"
                        desktop_dir.mkdir(parents=True, exist_ok=True)
                        out_path = desktop_dir / safe_name
                        out_path.write_text(body, encoding="utf-8")
                        if bool(step_json.get("open", True)):
                            try:
                                os.startfile(str(out_path))
                            except Exception:
                                pass
                        self._log(f"[WriteTxt] 已写入 {out_path} ({len(body)}字)")
                        post_note = f"已成功将 {len(body)} 字写入桌面文件 {out_path.name} 并打开，内容已落盘；若核心主目标已达成请立刻返回 gd=true, s='done'，严禁重复写入！"
                        force_changed = True
                elif op_type == "copy_text":
                    copy_body = str(step_json.get("text") or "").strip()
                    if not copy_body and memo_items:
                        copy_body = "\n".join(memo_items)
                    if not copy_body:
                        action_warning = "copy_text 的 text 为空，请从截图直接读出原文填入 text"
                    elif _set_clipboard_text(copy_body):
                        self._log(f"[CopyText] 已写入剪贴板 ({len(copy_body)}字): {copy_body[:40]!r}")
                        post_note = f"已成功将 {len(copy_body)} 字原文直接写入系统剪贴板；若核心目标仅是复制该内容请立刻返回 gd=true, s='done'！"
                        force_changed = True
                    else:
                        action_warning = "系统剪贴板占用写入失败，请重试"
                elif op_type == "type":
                    txt = str(step_json.get("text") or "")
                    clr = bool(step_json.get("clr", False))
                    enter = bool(step_json.get("enter", False))
                    if enter and not txt.endswith("\n"):
                        txt += "\n"
                    if px_coord:
                        injector.click(px_coord[0], px_coord[1], button="left", count=1, smooth_ms=smooth_ms)
                        time.sleep(0.12)
                    if txt:
                        injector.type_text(txt, prefer_clipboard=True, clear_first=clr)
                elif op_type == "hotkey":
                    if px_coord and not (px_coord[0] == 0 and px_coord[1] == 0):
                        injector.move_to(px_coord[0], px_coord[1], duration_ms=smooth_ms)
                        time.sleep(0.025)
                    keys = step_json.get("k") or step_json.get("keys") or []
                    if keys:
                        injector.press_keys(keys)
                elif op_type == "scroll":
                    direction = str(step_json.get("dir", "down")).lower()
                    amt = min(6, max(1, abs(int(step_json.get("n") or 3))))
                    pixels = amt if direction in ("up", "right") else -amt
                    injector.scroll(
                        pixels=pixels,
                        horizontal=(direction in ("left", "right")),
                        x=px_coord[0] if px_coord else None,
                        y=px_coord[1] if px_coord else None,
                    )
                elif op_type == "wait":
                    time.sleep(min(2.0, max(0.1, float(step_json.get("ms") or 400) / 1000.0)))
                cmd_end_us = self._now_rel_us()
        finally:
            if lock_ctx is not None:
                lock_ctx.release()

        if stale_aborted:
            return {
                "executed": False,
                "preempted": False,
                "stale_aborted": True,
                "stale_reason": stale_reason,
                "fresh_frame": live_fresh_frame,
                "fresh_ts_us": live_fresh_ts_us,
                "action_id": action_id,
                "pixel_coordinate": px_coord,
                "next_frame": live_fresh_frame or frame,
                "diff_info": {"global_mad": 0.0, "local_mad": 0.0, "micro_mad": 0.0, "micro_changed_ratio": 0.0},
                "screen_changed": False,
            }

        if action_warning:
            if self._timeline is not None:
                self._timeline.end_ai_action_window()
            return {
                "executed": False,
                "preempted": False,
                "action_id": action_id,
                "pixel_coordinate": px_coord,
                "next_frame": frame,
                "diff_info": {"global_mad": 0.0, "local_mad": 0.0, "micro_mad": 0.0, "micro_changed_ratio": 0.0},
                "screen_changed": False,
                "warning": action_warning,
                "cmd_start_us": cmd_start_us,
                "cmd_end_us": cmd_end_us,
                "post_frame_ts_us": frame_ts_us,
                "batch_count": batch_count,
                "freshness_ms": round(max(0, cmd_start_us - frame_ts_us) / 1000.0, 1) if frame_ts_us > 0 else 0.0,
            }

        # 统一高清 1920w Q=85，使用正确换算的 target_norm 对比微区变化
        cap_w = self._cfg.planner_width
        cap_q = max(85, int(self._cfg.planner_jpeg_quality))
        try:
            if fast_game_mode:
                time.sleep(0.10)
                next_frame = self._capturer.capture_resized_jpeg(target_width=cap_w, quality=cap_q)
                diff_info = compute_frame_diff(
                    frame.jpeg_bytes,
                    next_frame.jpeg_bytes,
                    norm_coord=target_norm,
                )
                screen_changed = force_changed or is_frame_changed(diff_info)
            elif self._screen_watcher is not None and self._screen_watcher.current_frame_seq() > 0:
                tmo_map = {"hotkey": 0.45, "type": 0.48, "left_click": 0.65, "double_click": 1.20, "scroll": 0.40, "mouse_move": 0.35}
                self._screen_watcher.wait_for_settle(
                    pre_seq,
                    timeout_sec=tmo_map.get(op_type, 0.65),
                    settle_sec=0.12,
                    cancel_check=cancel_check,
                )
                next_frame = self._capturer.capture_resized_jpeg(
                    target_width=cap_w,
                    quality=cap_q,
                )
                diff_info = compute_frame_diff(
                    frame.jpeg_bytes,
                    next_frame.jpeg_bytes,
                    norm_coord=target_norm,
                )
                screen_changed = force_changed or is_frame_changed(diff_info)
            else:
                if op_type == "double_click":
                    w1, w2 = 0.45, 0.60
                elif op_type in ("left_click", "hotkey"):
                    w1, w2 = 0.28, 0.30
                else:
                    w1, w2 = min(0.28, float(self._cfg.gui_post_action_wait_sec)), 0.0
                time.sleep(w1)
                next_frame = self._capturer.capture_resized_jpeg(
                    target_width=self._cfg.planner_width,
                    quality=self._cfg.planner_jpeg_quality,
                )
                diff_info = compute_frame_diff(
                    frame.jpeg_bytes,
                    next_frame.jpeg_bytes,
                    norm_coord=target_norm,
                )
                if w2 > 0 and not is_frame_changed(diff_info) and diff_info["global_mad"] < 1.2:
                    time.sleep(w2)
                    next_frame = self._capturer.capture_resized_jpeg(
                        target_width=self._cfg.planner_width,
                        quality=self._cfg.planner_jpeg_quality,
                    )
                    diff_info = compute_frame_diff(
                        frame.jpeg_bytes,
                        next_frame.jpeg_bytes,
                        norm_coord=target_norm,
                    )
                screen_changed = force_changed or is_frame_changed(diff_info)
            post_frame_ts_us = self._now_rel_us()
            if self._screen_watcher is not None:
                self._screen_watcher.push_snapshot(next_frame.jpeg_bytes, next_frame.width, next_frame.height)
        finally:
            if self._timeline is not None:
                self._timeline.end_ai_action_window()
                self._timeline.append(
                    "action_settled",
                    "ai_action",
                    {
                        "action_id": action_id,
                        "op_type": op_type,
                        "changed": screen_changed,
                        "global_mad": diff_info.get("global_mad"),
                        "cmd_start_us": cmd_start_us,
                        "cmd_end_us": cmd_end_us,
                        "batch_count": batch_count,
                    },
                )

        freshness_ms = round(max(0, cmd_start_us - frame_ts_us) / 1000.0, 1) if frame_ts_us > 0 else 0.0
        return {
            "executed": True,
            "preempted": False,
            "action_id": action_id,
            "pixel_coordinate": px_coord,
            "next_frame": next_frame,
            "diff_info": diff_info,
            "screen_changed": screen_changed,
            "post_note": post_note,
            "frame_ts_us": frame_ts_us,
            "cmd_start_us": cmd_start_us,
            "cmd_end_us": cmd_end_us,
            "post_frame_ts_us": post_frame_ts_us,
            "freshness_ms": freshness_ms,
            "batch_count": batch_count,
        }

    @staticmethod
    def _is_contradictory_done_reason(reason: str) -> bool:
        """拦截自相矛盾的 done（例如 s='done' 但理由明确写着未生效/点偏/继续播放）。"""
        txt = (reason or "").strip()
        if not txt:
            return False
        fail_markers = (
            "未生效",
            "未成功",
            "未变化",
            "没生效",
            "没反应",
            "没有变化",
            "点偏",
            "继续播放",
            "仍在播放",
            "未关闭",
            "未打开",
            "未暂停",
            "未能暂停",
            "未能打开",
            "未能关闭",
            "未能完成",
            "点击失败",
            "操作失败",
            "执行失败",
            "目标未达成",
            "需点击",
            "需要点击",
            "请点击",
            "待点击",
            "尚需",
            "还需",
            "仍需",
            "下一步点击",
            "先点击",
        )
        return any(m in txt for m in fail_markers)

    def run_goal(
        self,
        goal: str = "",
        success_criteria: str = "",
        instruction: str = "",
        max_steps: Optional[int] = None,
        dry_run: bool = False,
        cancel_check: Optional[Callable[[], bool]] = None,
        epoch: Optional[int] = None,
        primary_goal: str = "",
        interjection: str = "",
        intent_hint: str = "auto",
        speculative: bool = False,
        decomposed: Optional[dict[str, str]] = None,
        prefetched_frame: Any = None,
    ) -> dict[str, Any]:
        """长任务闭环：3.8-flash 唯一目标大脑 + 全双工半句预测预备 + JEV目标自检 + Prefix Cache。"""
        goal_text = (goal or instruction).strip()
        if not goal_text:
            return {"ok": False, "status": "failure", "reason": "缺少操作目标", "steps": []}

        fg_init = get_foreground_window_info()
        fg_game_proc = is_foreground_game_process()
        prev_unfinished = self._active_goal if (not self._active_goal_done and self._active_goal) else ""
        prev_is_continuous = bool(
            prev_unfinished
            and is_continuous_task(
                prev_unfinished,
                fg_is_game=bool(_is_game_goal(prev_unfinished) or fg_game_proc),
            )
        )
        interjection_text = (interjection or "").strip()
        if primary_goal:
            core_goal = primary_goal.strip()
        elif prev_unfinished:
            pure_resume_words = ("继续", "继续执行", "执行", "接着", "接着来", "继续吧", "好的", "开始")
            looks_like_new_goal = (
                len(goal_text) >= 6
                and any(k in goal_text for k in ("打开", "进入", "启动", "帮我玩", "玩一局", "退出", "关闭", "画一个", "画一"))
            )
            if goal_text in pure_resume_words:
                core_goal = prev_unfinished
            elif prev_is_continuous and not looks_like_new_goal:
                core_goal = prev_unfinished
                if not interjection_text and goal_text != prev_unfinished:
                    interjection_text = goal_text
            else:
                core_goal = goal_text
        else:
            core_goal = goal_text
        resolved_goal = core_goal
        # 立即锁定当前未完成主目标，避免长任务执行中被语音插话抢占时因 _active_goal 仍空而丢失主目标并误清空后勤
        if not dry_run and not speculative:
            self._active_goal = core_goal
            self._active_goal_done = False
        decomp_info = decomposed or {}
        is_game = _is_game_goal(core_goal)
        fg_is_game = bool(is_game or fg_game_proc)
        is_continuous = is_continuous_task(core_goal, fg_is_game=fg_is_game)
        if speculative:
            default_limit = 1
        else:
            default_limit = (
                min(self._cfg.gui_max_steps_hard_limit, 60) if is_continuous else self._cfg.gui_max_steps_default
            )
        steps_limit = max(
            1,
            min(
                self._cfg.gui_max_steps_hard_limit,
                int(max_steps if max_steps is not None else default_limit),
            ),
        )
        if self._timeline is not None:
            self._timeline.append("task_started", "planner", {"goal": goal_text, "epoch": epoch})

        # T0：0ms 同步初始化状态机1，非阻塞预热状态机2（有则带上，没有绝不等待）
        fsm_goal_display = f"{core_goal}（优先处理：{interjection_text}）" if interjection_text else core_goal
        snap_init_fsm = self._task_fsm.begin_task(
            goal=fsm_goal_display,
            epoch=epoch,
            screen=fg_init.get("title", ""),
            fg_is_game=fg_is_game,
        )
        self._emit_debug(
            "fsm",
            {
                "goal": snap_init_fsm.root_goal,
                "mode": snap_init_fsm.task_mode,
                "phase": snap_init_fsm.phase,
                "screen": snap_init_fsm.screen,
                "directive": snap_init_fsm.directive,
                "updated_at": time.strftime("%H:%M:%S"),
            },
        )
        init_app_key, _ = self._playbook_fsm.ensure_playbook(
            exe=fg_init.get("exe", ""),
            title=fg_init.get("title", ""),
            goal_text=core_goal,
            allow_search=(not dry_run and not speculative),
            block_if_game_missing=False,
        )
        last_logistics_app = ""
        logistics_seen_main_stage = False
        if not interjection_text and not dry_run:
            if self._logistics is not None:
                if init_app_key and self._logistics.activate_app(init_app_key):
                    last_logistics_app = init_app_key
                    logistics_seen_main_stage = True
                else:
                    self._logistics.clear()
        next_step_short_think = False
        last_action_px: Optional[list[float]] = None
        last_action_end_px: Optional[list[float]] = None
        # 锯齿形阶段 Checkpoint 缓存窗状态
        stage_summaries: list[str] = []
        stage_records: list[dict[str, Any]] = []
        stage_turns_in_window = 0
        stage_counter = 0
        anchored_logistics_ver = 0
        frame_ts_us = 0
        frame_seq_at_capture = 0
        consecutive_stale_aborts = 0

        def _build_anchor_text(lg_compact_txt: str = "", pb_hint: str = "") -> str:
            a_parts = [f"【锚定总目标】：{core_goal}"]
            if success_criteria:
                a_parts.append(f"【完成判据】：{success_criteria}")
            if instruction and instruction != goal_text:
                a_parts.append(f"【初始线索】：{instruction}")
            mem_txt = self._memory_text()
            if mem_txt:
                a_parts.append(mem_txt)
            if lg_compact_txt:
                a_parts.append(lg_compact_txt)
            elif pb_hint:
                a_parts.append(pb_hint[:280])
            return "\n".join(a_parts)

        history: list[dict[str, Any]] = []
        memo_items: list[str] = []
        # 静态 System Prompt 作为 Prefix Cache 锚点（pixel 模式自动声明使用截图实际像素坐标系）
        sys_prompt = FAST_PLANNER_SYSTEM_PROMPT
        if self._cfg.planner_coord_mode == "pixel":
            sys_prompt = sys_prompt.replace(
                "你是 Shydive Windows 桌面全能执行主机，操控真实操作系统键鼠（CUA）。",
                "你是 Shydive Windows 桌面全能执行主机，操控真实操作系统键鼠（CUA；所有坐标 p/p2/bbox 必须直接输出当前截图真实像素，严禁归一化到1000）。",
            )
        conv_messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        current_frame = None
        last_screen = ""
        last_plan = ""
        final_status = "completed"
        final_reason = ""
        last_action = ""
        total_cached_tokens = 0
        last_annotate_cmd: Optional[dict[str, Any]] = None
        pending_dynamic_obs = ""

        def is_cancelled() -> bool:
            if cancel_check and cancel_check():
                return True
            if self._timeline is not None and not self._timeline.is_epoch_active(epoch):
                return True
            return False

        route, hinted_op, hinted_extra = classify_route(goal_text)
        is_reaction = _is_reaction_goal(goal_text)
        fast_reaction_next = is_reaction
        def _screen_px_to_frame_px(pt: Any, frame) -> Optional[list[int]]:
            if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                return None
            fx = int(round((float(pt[0]) - frame.monitor.left) / max(1, frame.monitor.width - 1) * max(1, frame.width - 1)))
            fy = int(round((float(pt[1]) - frame.monitor.top) / max(1, frame.monitor.height - 1) * max(1, frame.height - 1)))
            return [max(0, min(max(0, frame.width - 1), fx)), max(0, min(max(0, frame.height - 1), fy))]

        def _prepare_visual_b64(frame) -> tuple[str, str]:
            # 每帧常显轻量高亮光标（极速反应抢点模式除外），若上步有点击/拖拽则同时标注红白十字真实落点
            if fast_reaction_next:
                return frame.jpeg_b64, ""
            cur = get_cursor_info(frame.monitor)
            marked = draw_cursor_indicator(
                frame.jpeg_bytes,
                cur["norm"],
                last_action_px=last_action_px,
                last_action_end_px=last_action_end_px,
            )
            cross_hint = ""
            if last_action_px is not None:
                cross_hint = f"；红白十字=上步真实落点 px={last_action_px}" + (
                    f" -> 橙环终点 px={last_action_end_px}" if last_action_end_px is not None else ""
                )
            if self._cfg.planner_coord_mode == "pixel":
                cx_i = int(round(cur["norm"][0] / 1000.0 * max(1, frame.width - 1)))
                cy_i = int(round(cur["norm"][1] / 1000.0 * max(1, frame.height - 1)))
                return (
                    marked,
                    f"（帧#{step_idx} | 当前截图分辨率={frame.width}x{frame.height}：所有坐标 p/p2/bbox 必须输出此图实际像素 x∈[0,{frame.width}], y∈[0,{frame.height}]；青圈白色箭头尖端即鼠标实时位置 px=[{cx_i},{cy_i}]{cross_hint}）",
                )
            return marked, f"（帧#{step_idx}：图中青圈白色箭头尖端即鼠标实时位置 norm={cur['norm']}{cross_hint}）"

        for step_idx in range(1, steps_limit + 1):
            if is_cancelled():
                final_status = "preempted"
                final_reason = "已被新的用户语音指令抢占取消"
                break

            # 通道 A：第 1 步命中单步明确复杂动作，0ms 直派 gui-plus (1600x900)
            if step_idx == 1 and route == "gui_direct":
                hd_frame = self._capturer.capture_resized_jpeg(
                    target_width=self._cfg.gui_width,
                    quality=self._cfg.gui_jpeg_quality,
                )
                self._log(f"[Router:0ms -> GUI-Plus] 命中复杂动作({hinted_op})，跳过3.8-flash直派高清定位")
                spec = {
                    "op_type": hinted_op,
                    "target_desc": instruction.strip() or goal_text,
                    **hinted_extra,
                }
                step_out = self._gui_agent.execute_action_spec(
                    action_spec=spec,
                    frame=hd_frame,
                    timeline=self._timeline,
                    screen_watcher=self._screen_watcher,
                    epoch=epoch,
                    dry_run=dry_run,
                    step_idx=step_idx,
                    cancel_check=is_cancelled,
                )
                if step_out.get("preempted"):
                    final_status = "preempted"
                    final_reason = "已被新的用户语音指令抢占取消"
                    break
                rec = step_out["record"]
                rec["routed_to"] = "gui_direct"
                rec["planner_instruction"] = f"{rec.get('op_type')}({goal_text})"
                rec["planner_latency_sec"] = rec.get("latency_sec", 0.0)
                rec["planner_screen"] = rec.get("current_screen") or "桌面"
                if rec.get("current_screen"):
                    last_screen = rec["current_screen"]
                history.append(rec)
                last_action = rec.get("action", last_action)

                if dry_run:
                    final_status = "completed"
                    final_reason = f"0ms直派GUI-Plus定位成功：{rec.get('action')} {rec.get('pixel_coordinate')}"
                    break
                if step_out.get("terminated"):
                    final_status = str(rec.get("status", "success"))
                    final_reason = str(rec.get("reason", "")) or last_screen
                    break

                current_frame = self._capturer.capture_resized_jpeg(
                    target_width=self._cfg.planner_width,
                    quality=self._cfg.planner_jpeg_quality,
                )
                continue

            if current_frame is None:
                if step_idx == 1 and prefetched_frame is not None and not fast_reaction_next:
                    current_frame = prefetched_frame
                    prefetched_frame = None
                else:
                    if fast_reaction_next:
                        cap_w, cap_q = self._cfg.reaction_width, self._cfg.reaction_jpeg_quality
                    else:
                        cap_w, cap_q = self._cfg.planner_width, max(85, int(self._cfg.planner_jpeg_quality))
                    current_frame = self._capturer.capture_resized_jpeg(
                        target_width=cap_w,
                        quality=cap_q,
                    )
                frame_ts_us = self._now_rel_us()
            elif frame_ts_us <= 0:
                frame_ts_us = self._now_rel_us()
            frame_seq_at_capture = self._screen_watcher.current_frame_seq() if self._screen_watcher is not None else 0
            plan_fg_hwnd = int(get_foreground_window_info().get("hwnd") or 0)

            # 锯齿形阶段 Checkpoint 共享缓存协同：纯净软件版本后勤锚定 + 动态思考开关 + 自然换阶段/满6轮折叠卸载旧图
            cur_app_label = ""
            pb_st_line = ""
            ledger_now = self._task_fsm.format_for_host()
            if not dry_run and not speculative and not is_reaction:
                fg_st = get_foreground_window_info()
                cur_app_key, pb_st_line = self._playbook_fsm.ensure_playbook(
                    exe=fg_st.get("exe", ""),
                    title=fg_st.get("title", ""),
                    goal_text=core_goal,
                    allow_search=False,
                    block_if_game_missing=False,
                )
                cur_app_label = (fg_st.get("title") or "").strip()[:36] or cur_app_key or ""
                recent_tr = " | ".join(
                    f"#{h.get('step')}:{h.get('planner_instruction') or h.get('action')}->{'有变化' if h.get('screen_changed') else '无变化!'}"
                    for h in history[-4:]
                )
                cur_fsm = self._task_fsm.get_snapshot()
                prev_wait_changed = bool(
                    history and history[-1].get("action") == "wait" and history[-1].get("screen_changed")
                )
                prev_was_quiet_wait = bool(
                    history and history[-1].get("action") == "wait" and not history[-1].get("screen_changed")
                )
                scr_check = f"{last_screen} {fg_st.get('title', '')}".lower()
                is_lobby_or_summary = any(k in scr_check for k in ("结算", "再玩一次", "已找到", "加载", "大厅"))
                main_stage_entered = bool(
                    not is_lobby_or_summary
                    and not logistics_seen_main_stage
                    and (prev_wait_changed or step_idx >= 3)
                )
                if self._logistics is not None:
                    app_changed = bool(
                        cur_app_key and cur_app_key != last_logistics_app and not cur_app_key.startswith("system_")
                    )
                    if app_changed and self._logistics.activate_app(cur_app_key):
                        last_logistics_app = cur_app_key
                        logistics_seen_main_stage = True
                    elif cur_app_key and not cur_app_key.startswith("system_") and not self._logistics.has_app_plan(cur_app_key):
                        if step_idx == 1 or app_changed or main_stage_entered:
                            fired_lg = self._logistics.request_strategy_async(
                                frame_b64=current_frame.jpeg_b64,
                                root_goal=core_goal,
                                playbook_text=pb_st_line,
                                user_feedback=interjection_text,
                                recent_trace=recent_tr,
                                app_label=cur_app_label,
                                step_idx=step_idx,
                                min_interval_sec=60.0,
                                force=(step_idx == 1 or main_stage_entered),
                                app_key=cur_app_key,
                            )
                            if fired_lg:
                                last_logistics_app = cur_app_key
                                if main_stage_entered:
                                    logistics_seen_main_stage = True
                    elif is_continuous and (app_changed or (main_stage_entered and not self._logistics.has_active_plan())):
                        fired_lg = self._logistics.request_strategy_async(
                            frame_b64=current_frame.jpeg_b64,
                            root_goal=core_goal,
                            playbook_text=pb_st_line,
                            user_feedback=interjection_text,
                            recent_trace=recent_tr,
                            app_label=cur_app_label,
                            step_idx=step_idx,
                            min_interval_sec=60.0,
                            force=main_stage_entered,
                            app_key=cur_app_key,
                        )
                        if fired_lg:
                            last_logistics_app = cur_app_key
                            if main_stage_entered:
                                logistics_seen_main_stage = True

                in_transition_screen = any(
                    k in (last_screen or "")
                    for k in ("战斗", "交战", "开战", "加载", "载入", "过场", "过渡", "倒计时")
                )
                snap_lg = self._logistics.get_snapshot() if self._logistics is not None else None
                lg_updated = bool(snap_lg and snap_lg.guide_text and int(snap_lg.version) > anchored_logistics_ver)
                in_hold_or_transition = bool(cur_fsm.directive == "HOLD" or in_transition_screen)
                should_rollover = bool(
                    (prev_wait_changed and stage_turns_in_window > 0 and not in_hold_or_transition)
                    or stage_turns_in_window >= 6
                    or lg_updated
                )
                if should_rollover:
                    if stage_records:
                        stage_counter += 1
                        stage_summaries.append(self._build_stage_summary(stage_counter, stage_records))
                        stage_summaries = stage_summaries[-6:]
                    lg_compact = (
                        self._logistics.format_compact_for_host(max_chars=1200)
                        if self._logistics is not None
                        else ""
                    )
                    if snap_lg is not None and snap_lg.guide_text:
                        anchored_logistics_ver = int(snap_lg.version)
                    anchor_txt = _build_anchor_text(lg_compact, pb_st_line)
                    conv_messages = self._rebuild_sawtooth_context(sys_prompt, anchor_txt, stage_summaries)
                    stage_turns_in_window = 0
                    stage_records = []
                    self._log(
                        f"[ContextRollover] 阶段#{stage_counter} 卸载旧图折叠 -> "
                        f"summaries={len(stage_summaries)} anchor_lg_v={anchored_logistics_ver}"
                    )

            # 兜底防极端异常增长（正常情况下已由上述锯齿形 Checkpoint 在 6 步内折叠，阶段内严禁删头以保 Prefix Cache）
            if len(conv_messages) > 20:
                self._compact_conv_messages(conv_messages, keep_recent_turns=6, keep_recent_images=6)

            # 构造 Append-Only 用户消息（静态目标与记忆在前，动态时间戳放末尾以保护 Prefix Cache）
            if len(conv_messages) == 1:
                u_parts: list[str] = []
                if speculative:
                    u_parts.append(
                        f"【全双工半句预测（用户正在说话、尚未说完，仅执行无害预备动作如 hover 移近目标或展开对应面板，gd 必须为 false）】：{goal_text}"
                    )
                    if any(decomp_info.get(k) for k in ("obj", "act", "val")):
                        u_parts.append(
                            f"【Realtime实时拆解】：对象(obj)={decomp_info.get('obj') or '待定'} | "
                            f"预测动作(act)={decomp_info.get('act') or '待定'} | 参数(val)={decomp_info.get('val') or '尚未说出'}"
                        )
                    if prev_unfinished:
                        u_parts.append(f"【上轮未完成主目标】：{prev_unfinished}")
                elif interjection_text:
                    u_parts.append(
                        f"【用户最新急迫指令/纠偏（最高优先级，请立刻先执行此要求！）】：{interjection_text}"
                    )
                    u_parts.append(f"【所属持续总目标】：{core_goal}")
                    if any(decomp_info.get(k) for k in ("obj", "act", "val")):
                        u_parts.append(
                            f"【Realtime拆解】：obj={decomp_info.get('obj') or '-'} | act={decomp_info.get('act') or '-'} | val={decomp_info.get('val') or '-'}"
                        )
                else:
                    u_parts.append(f"【用户任务】：{core_goal}")
                    if any(decomp_info.get(k) for k in ("obj", "act", "val")):
                        u_parts.append(
                            f"【Realtime拆解】：obj={decomp_info.get('obj') or '-'} | act={decomp_info.get('act') or '-'} | val={decomp_info.get('val') or '-'}"
                        )
                if success_criteria:
                    u_parts.append(f"【完成判据】：{success_criteria}")
                if instruction and instruction != goal_text:
                    u_parts.append(f"【初始线索】：{instruction}")
                mem = self._memory_text()
                if mem:
                    u_parts.append(mem)
                u_parts.append(f"【步数】：{step_idx}/{steps_limit}")
                if history:
                    u_parts.append("【前置步骤已执行记录（避免重复或与先前动作打架）】：")
                    for h in history:
                        u_parts.append(
                            f"- 第{h.get('step')}步: {h.get('planner_instruction') or h.get('action')} "
                            f"coord={h.get('pixel_coordinate')} -> {'有变化' if h.get('screen_changed') else '无变化'}"
                            + (f" (警告:{h.get('warning')})" if h.get("warning") else "")
                        )
                if self._timeline is not None:
                    recent = self._timeline.recent_events(limit=3)
                    if recent:
                        u_parts.append(
                            "【时间轴】：" + " | ".join(f"+{e.rel_ms}ms:{e.event_type}" for e in recent)
                        )
                u_parts.append(
                    format_os_context_line(
                        current_frame.monitor,
                        frame_width=current_frame.width,
                        frame_height=current_frame.height,
                        coord_mode=self._cfg.planner_coord_mode,
                    )
                )
                if not fast_reaction_next and not is_game:
                    uia_line = format_uia_context_line(
                        monitor=current_frame.monitor,
                        frame_width=current_frame.width,
                        frame_height=current_frame.height,
                        coord_mode=self._cfg.planner_coord_mode,
                    )
                    if uia_line:
                        u_parts.append(uia_line)
                if fast_reaction_next:
                    u_parts.append("【极速反应模式】：若目标变化已出现请把 \"s\":\"go\",\"a\":\"click\",\"p\":[x,y] 放最前面；尚未变色请立刻返回 s=\"wait\"。")
                img_b64, cursor_note = _prepare_visual_b64(current_frame)
                if self._coach_agent is not None:
                    fg_now = get_foreground_window_info()
                    app_key = normalize_app_key(fg_now.get("exe", ""), fg_now.get("title", ""))
                    # 0ms 读取本地持久记忆本，同时并行启动 CoachAgent 后台思考总目标、执行思路与软件操作指南（零阻塞！）
                    cached_guide = self._coach_agent.format_guide_for_brain(app_key)
                    if cached_guide:
                        u_parts.append(cached_guide)
                    fresh_strat = self._coach_agent.consume_fresh_strategy(app_key)
                    if fresh_strat:
                        u_parts.append(fresh_strat)
                    if not dry_run and not speculative:
                        # 若当前是全新任务（无未完成前序目标），重置 Coach 多轮会话；若是追问/追加，复用多轮上下文命中 Prefix Cache！
                        is_fresh_task = not bool(prev_unfinished)
                        self._coach_agent.start_parallel_plan(
                            app_key=app_key,
                            exe=fg_now.get("exe", ""),
                            title=fg_now.get("title", ""),
                            goal_text=core_goal if not interjection_text else f"{core_goal}（用户追加：{interjection_text}）",
                            frame_b64=img_b64,
                            reset_conv=is_fresh_task,
                            epoch_check=lambda: not is_cancelled(),
                        )
                if cursor_note:
                    u_parts.append(cursor_note)
                if ledger_now:
                    u_parts.append(ledger_now)
                if self._logistics is not None:
                    snap_lg_u = self._logistics.get_snapshot()
                    if snap_lg_u is not None and snap_lg_u.guide_text and int(snap_lg_u.version) > anchored_logistics_ver:
                        anchored_logistics_ver = int(snap_lg_u.version)
                        u_parts.append(self._logistics.format_compact_for_host(max_chars=1200))
                    elif pb_st_line:
                        u_parts.append(pb_st_line[:260])
                elif pb_st_line:
                    u_parts.append(pb_st_line[:260])
                user_text = "\n".join(u_parts)
            else:
                if history:
                    prev_h = history[-1]
                    changed_lbl = "明显变化" if prev_h.get("screen_changed") else "无明显变化"
                    fb_lines = [
                        (
                            f"第{prev_h['step']}步执行结果：{prev_h.get('planner_instruction')} -> {changed_lbl}"
                            f"(mad={prev_h.get('global_mad')}, micro_mad={prev_h.get('micro_mad')}, "
                            f"micro_ratio={prev_h.get('micro_changed_ratio')})"
                        ),
                        f"请基于最新截图继续（第 {step_idx}/{steps_limit} 步）：",
                    ]
                    if prev_h.get("frame_ts_us") and prev_h.get("cmd_start_us"):
                        fb_lines.append(
                            f"[微秒因果对齐: 决策帧={prev_h.get('frame_ts_us')}us -> "
                            f"执行={prev_h.get('cmd_start_us')}..{prev_h.get('cmd_end_us')}us"
                            f"(新鲜度{prev_h.get('freshness_ms', 0)}ms, 批处理={prev_h.get('batch_count', 1)}步) -> "
                            f"验收帧={prev_h.get('post_frame_ts_us')}us]"
                        )
                    if pending_dynamic_obs:
                        fb_lines.append(f"【Realtime动态实录】：{pending_dynamic_obs}")
                        pending_dynamic_obs = ""
                    if prev_h.get("warning"):
                        fb_lines.append(f"【拦截/执行警告】：{prev_h['warning']}")
                    if prev_h.get("post_note"):
                        fb_lines.append(f"【系统落地确认】：{prev_h['post_note']}")
                    if memo_items:
                        fb_lines.append("【随身笔记板（已收集，永不丢失）】：\n" + "\n".join(memo_items))
                    if self._coach_agent is not None:
                        fg_step = get_foreground_window_info()
                        ak_step = normalize_app_key(fg_step.get("exe", ""), fg_step.get("title", ""))
                        fresh_strat = self._coach_agent.consume_fresh_strategy(ak_step)
                        if fresh_strat:
                            fb_lines.append(fresh_strat)
                    fb_lines.append(f"【JEV目标自检】：请核对核心主目标“{core_goal}”在最新截图中是否已达成（输出 g 与 gd=true/false）。")
                    if prev_h.get("action") == "annotate_follow":
                        fb_lines.append("用户已按指引完成上一步操作并切换画面，请评估目标进度：若已完成请返回 s='done'（并清空指引），否则请给出下一步 s='annotate'。")
                    elif prev_h.get("screen_changed"):
                        fb_lines.append(
                            "上步后画面有变化（注意：音乐播放/歌词滚动/鼠标移动也会引起微变，绝不能据此盲目假定已达成！）："
                            "必须亲眼核对图中红白小准星是否压在目标控件正中心且目标状态已真实翻转；"
                            "若落点偏在空白处或边缘，立刻按偏差方向微调坐标重新点击，确认真实达成后再返回 s='done'。"
                        )
                    else:
                        fb_lines.append("上步画面无变化：先核对目标是否本就处于目标态；确认未点中再微调坐标、改用右键/拖拽/双击或快捷键，严禁连续死磕同一无效点击！")
                else:
                    fb_lines = [f"【新阶段首步】：请基于最新截图继续推进“{core_goal}”（第 {step_idx}/{steps_limit} 步）："]
                fb_lines.append(
                    format_os_context_line(
                        current_frame.monitor,
                        frame_width=current_frame.width,
                        frame_height=current_frame.height,
                        coord_mode=self._cfg.planner_coord_mode,
                    )
                )
                if not fast_reaction_next and not is_game:
                    uia_line = format_uia_context_line(
                        monitor=current_frame.monitor,
                        frame_width=current_frame.width,
                        frame_height=current_frame.height,
                        coord_mode=self._cfg.planner_coord_mode,
                    )
                    if uia_line:
                        fb_lines.append(uia_line)
                if fast_reaction_next:
                    fb_lines.append("【极速反应模式】：变化已发生！请把 \"s\":\"go\",\"a\":\"click\",\"p\":[x,y] 放最前面且尽量简短！")
                img_b64, cursor_note = _prepare_visual_b64(current_frame)
                if cursor_note:
                    fb_lines.append(cursor_note)
                if ledger_now:
                    fb_lines.append(ledger_now)
                user_text = "\n".join(fb_lines)

            user_content: list[dict[str, Any]] = [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                {"type": "text", "text": user_text},
            ]
            conv_messages.append({"role": "user", "content": user_content})

            plan_seq = self._screen_watcher.current_frame_seq() if self._screen_watcher else 0
            early_dt: Optional[float] = None
            early_state: dict[str, Any] = {"fired": False, "op_type": None, "norm_p": None, "px": None, "action_id": None}
            use_short_think = bool(next_step_short_think and not dry_run and not fast_reaction_next)
            next_step_short_think = False
            if fast_reaction_next and not dry_run:
                def _fire_early_click(e_op: str, e_norm_p: list[float]) -> None:
                    if is_cancelled():
                        return
                    px_e, py_e = self._coord_to_screen_px(e_norm_p, current_frame)
                    act_id = f"early_{epoch or 0}_{step_idx}_{int(time.monotonic() * 1000) % 100000}"
                    lock_ctx = self._timeline.input_lock if self._timeline is not None else None
                    if lock_ctx is not None:
                        lock_ctx.acquire()
                    try:
                        if is_cancelled():
                            return
                        if self._timeline is not None:
                            self._timeline.begin_ai_action_window(act_id)
                            self._timeline.append(
                                "action_executed",
                                "ai_action",
                                {"action_id": act_id, "op_type": e_op, "coord": [px_e, py_e], "early": True},
                            )
                        self._gui_agent._injector.click(
                            px_e,
                            py_e,
                            button="left",
                            count=(2 if e_op == "double_click" else 1),
                        )
                        early_state.update(
                            {"fired": True, "op_type": e_op, "norm_p": e_norm_p, "px": [px_e, py_e], "action_id": act_id}
                        )
                    finally:
                        if lock_ctx is not None:
                            lock_ctx.release()

                step_json, raw_reply, plan_dt, cached_tok, early_dt = self._call_flash_turn_stream(
                    conv_messages,
                    on_early_click=_fire_early_click,
                )
                if early_state["fired"] and early_dt is not None:
                    self._log(f"[EarlyClick] #{step_idx} 流式早停命中并点击 coord={early_state['px']} early_dt={early_dt:.3f}s")
            else:
                step_json, raw_reply, plan_dt, cached_tok = self._call_flash_turn(
                    conv_messages,
                    short_think=use_short_think,
                )
                if use_short_think:
                    self._log(f"[ShortThink] #{step_idx} 新分段短思考完成 dt={plan_dt:.2f}s")
            total_cached_tokens += cached_tok
            conv_messages.append({"role": "assistant", "content": raw_reply})

            if is_cancelled():
                final_status = "preempted"
                final_reason = "已被新的用户语音指令抢占取消"
                break

            # Stale Frame 防护：外部画面剧变则补最新图重算
            if (
                not dry_run
                and self._screen_watcher is not None
                and plan_seq > 0
                and self._screen_watcher.current_frame_seq() != plan_seq
            ):
                fresh = self._capturer.capture_resized_jpeg(
                    target_width=self._cfg.planner_width,
                    quality=self._cfg.planner_jpeg_quality,
                )
                if compute_frame_diff(current_frame.jpeg_bytes, fresh.jpeg_bytes)["global_mad"] >= 6.0:
                    current_frame = fresh
                    frame_ts_us = self._now_rel_us()
                    fresh_b64, fresh_note = _prepare_visual_b64(current_frame)
                    conv_messages.append(
                        {
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{fresh_b64}"}},
                                {
                                    "type": "text",
                                    "text": "刚才规划期间屏幕外部发生了明显变化，请基于这张最新截图重新决策："
                                    + (f"\n{fresh_note}" if fresh_note else ""),
                                },
                            ],
                        }
                    )
                    step_json, raw_reply, plan_dt, cached_tok = self._call_flash_turn(conv_messages)
                    total_cached_tokens += cached_tok
                    conv_messages.append({"role": "assistant", "content": raw_reply})

            s_flag = str(step_json.get("s") or step_json.get("status") or "go").strip().lower()
            think_txt = str(step_json.get("think") or "").strip()
            tracked_goal = str(step_json.get("g") or "").strip() or core_goal[:14]
            if step_json.get("g"):
                resolved_goal = str(step_json["g"]).strip()
            ins_flag = bool(step_json.get("ins", False))
            goal_done_flag = bool(step_json.get("gd", False))
            scr = str(step_json.get("scr") or step_json.get("current_screen") or "").strip()
            ui_analysis = str(step_json.get("ui") or "").strip()
            plan_txt = str(step_json.get("plan") or "").strip()
            why = str(step_json.get("why") or step_json.get("reason") or "").strip()
            new_memo = str(step_json.get("memo") or "").strip()
            if new_memo and new_memo not in memo_items:
                memo_items.append(new_memo)
                self._log(f"[Memo] #{step_idx} +{new_memo[:60]}")
            need_topic = str(step_json.get("need") or "").strip()
            if need_topic and not dry_run:
                fg_need = get_foreground_window_info()
                self._playbook_fsm.request_info_async(
                    topic=need_topic,
                    exe=fg_need.get("exe", ""),
                    title=fg_need.get("title", ""),
                    goal_text=core_goal,
                )
            host_need_think = bool(step_json.get("need_think", False))
            if host_need_think:
                next_step_short_think = True
                self._log(f"[FastBrain] #{step_idx} 主机主动开启轻度思考(need_think=True) -> 下拍冷静评估局势")
            raw_call_lg = step_json.get("call_logistics")
            host_call_logistics = False
            lg_topic = ""
            if isinstance(raw_call_lg, str):
                cleaned_lg = raw_call_lg.strip()
                if cleaned_lg and cleaned_lg.lower() not in ("false", "0", "none", "no"):
                    host_call_logistics = True
                    if cleaned_lg.lower() not in ("true", "1", "yes"):
                        lg_topic = cleaned_lg[:32]
            elif bool(raw_call_lg):
                host_call_logistics = True
            if host_call_logistics and self._logistics is not None and not dry_run and not is_reaction:
                fg_call = get_foreground_window_info()
                call_ak, call_pb_line = self._playbook_fsm.ensure_playbook(
                    exe=fg_call.get("exe", ""),
                    title=fg_call.get("title", ""),
                    goal_text=core_goal,
                    allow_search=False,
                    block_if_game_missing=False,
                )
                call_app_label = (fg_call.get("title") or "").strip()[:36] or call_ak or ""
                self._log(
                    f"[FastBrain] #{step_idx} 主机主动点查后勤"
                    + (f"(板块={lg_topic!r})" if lg_topic else "(全量刷新)")
                    + " -> 异步联网+思考生成"
                )
                recent_call_tr = " -> ".join(
                    f"#{h.get('step')}:{h.get('planner_instruction') or h.get('action')}"
                    for h in history[-3:]
                )
                self._logistics.request_strategy_async(
                    frame_b64=current_frame.jpeg_b64,
                    root_goal=core_goal,
                    playbook_text=call_pb_line,
                    user_feedback=interjection_text,
                    recent_trace=recent_call_tr,
                    app_label=call_app_label,
                    step_idx=step_idx,
                    min_interval_sec=15.0,
                    force=True,
                    topic=lg_topic,
                    app_key=call_ak,
                )
            if scr:
                last_screen = scr
            if plan_txt:
                last_plan = plan_txt

            if s_flag in ("done", "success"):
                final_reason = why or scr or "目标已达成"
                fsm_done = self._task_fsm.on_host_feedback(
                    step_idx=step_idx,
                    screen=scr,
                    action="verify_done",
                    screen_changed=False,
                    host_done=True,
                    host_why=final_reason,
                )
                if not dry_run and step_idx < steps_limit and fsm_done.directive != "FINISH":
                    self._log(
                        f"[TaskFSM] #{step_idx} 任务持续模式拦截子步done -> dir={fsm_done.directive} ({fsm_done.phase})"
                    )
                    if fsm_done.directive == "HOLD":
                        wait_end = time.monotonic() + 1.4
                        while time.monotonic() < wait_end and not is_cancelled():
                            time.sleep(0.2)
                        if is_cancelled():
                            final_status = "preempted"
                            final_reason = "已被新的用户语音指令抢占取消"
                            break
                    cap_w, cap_q = self._cfg.planner_width, max(85, int(self._cfg.planner_jpeg_quality))
                    current_frame = self._capturer.capture_resized_jpeg(target_width=cap_w, quality=cap_q)
                    last_action_px = None
                    last_action_end_px = None
                    history.append(loop_rec := {
                        "step": step_idx,
                        "action": "continue_loop",
                        "op_type": "continue_loop",
                        "tracked_goal": tracked_goal,
                        "goal_done": False,
                        "current_screen": scr,
                        "plan": plan_txt,
                        "planner_latency_sec": round(plan_dt, 3),
                        "cached_tokens": cached_tok,
                        "executed": False,
                        "screen_changed": False,
                        "status": "continue",
                        "reason": final_reason,
                        "post_note": (
                            f"【状态机1·任务持续模式】：当前处于「{fsm_done.phase}」，仅完成局部子步骤，总目标尚未终结！"
                            "请对照最新截图与状态机2攻略卡继续推进下一阶段或用 s='wait' 观察等待。"
                        ),
                    })
                    stage_records.append(loop_rec)
                    stage_turns_in_window += 1
                    continue
                final_status = "success"
                self._log(
                    f"[FastBrain] #{step_idx} done [Goal={tracked_goal!r} gd=True] [{scr}] "
                    f"{final_reason} dt={plan_dt:.2f}s cache={cached_tok} lg=v{anchored_logistics_ver}"
                )
                self._emit_debug(
                    "host",
                    {
                        "step": step_idx,
                        "action": "done",
                        "target": final_reason,
                        "coord": None,
                        "think": think_txt or final_reason,
                        "goal": tracked_goal,
                        "screen": scr,
                        "think_mode": ("🧠轻思考" if use_short_think else "⚡极速"),
                        "lg_ver": anchored_logistics_ver,
                        "dt": round(plan_dt, 2),
                        "cache": cached_tok,
                        "updated_at": time.strftime("%H:%M:%S"),
                    },
                )
                history.append(
                    {
                        "step": step_idx,
                        "action": "verify_done",
                        "op_type": "verify_done",
                        "tracked_goal": tracked_goal,
                        "goal_done": True,
                        "current_screen": scr,
                        "plan": plan_txt,
                        "planner_latency_sec": round(plan_dt, 3),
                        "cached_tokens": cached_tok,
                        "executed": False,
                        "status": "success",
                        "reason": final_reason,
                    }
                )
                break

            if s_flag in ("need_user", "failed"):
                final_status = "need_user" if s_flag == "need_user" else "failure"
                final_reason = why or "需要用户接管或任务失败"
                self._log(f"[FastBrain] #{step_idx} {final_status} [{scr}] {final_reason} dt={plan_dt:.2f}s cache={cached_tok}")
                history.append(
                    {
                        "step": step_idx,
                        "action": final_status,
                        "op_type": final_status,
                        "current_screen": scr,
                        "plan": plan_txt,
                        "planner_latency_sec": round(plan_dt, 3),
                        "cached_tokens": cached_tok,
                        "executed": False,
                        "status": final_status,
                        "reason": final_reason,
                    }
                )
                break

            if s_flag == "ask_coach":
                self._log(f"[FastBrain->Coach] #{step_idx} 主动请求思考指导 [{scr}] why={why!r} dt={plan_dt:.2f}s")
                coach_note = "当前未启用 CoachAgent，请结合截图自行探索。"
                if self._coach_agent is not None and not dry_run:
                    fg_c = get_foreground_window_info()
                    ak_c = normalize_app_key(fg_c.get("exe", ""), fg_c.get("title", ""))
                    c_b64, _ = _prepare_visual_b64(current_frame)
                    self._coach_agent.analyze_sync(
                        app_key=ak_c,
                        exe=fg_c.get("exe", ""),
                        title=fg_c.get("title", ""),
                        goal_text=core_goal,
                        frame_b64=c_b64,
                        stalled_reason=why or "3.8-flash 主动请求该界面的操作指南与下一步规划",
                    )
                    coach_note = self._coach_agent.consume_fresh_strategy(ak_c) or self._coach_agent.format_guide_for_brain(ak_c) or coach_note
                elif dry_run:
                    final_status = "completed"
                    final_reason = f"主动呼救 CoachAgent：{why}"
                    history.append(
                        {
                            "step": step_idx,
                            "action": "ask_coach",
                            "op_type": "ask_coach",
                            "current_screen": scr,
                            "reason": why,
                            "executed": False,
                        }
                    )
                    break
                history.append(
                    {
                        "step": step_idx,
                        "action": "ask_coach",
                        "op_type": "ask_coach",
                        "current_screen": scr,
                        "planner_instruction": f"ask_coach({why})",
                        "executed": False,
                        "screen_changed": False,
                        "post_note": coach_note,
                    }
                )
                continue

            if s_flag == "wait":
                self._log(
                    f"[FastBrain] #{step_idx} wait [{scr}] {why} dt={plan_dt:.2f}s "
                    f"lg=v{anchored_logistics_ver} (25ms 高速突变守望中...)"
                )
                self._emit_debug(
                    "host",
                    {
                        "step": step_idx,
                        "action": "wait",
                        "target": why or scr,
                        "coord": None,
                        "think": think_txt or why or "等待画面变化",
                        "goal": tracked_goal,
                        "screen": scr,
                        "think_mode": ("🧠轻思考" if use_short_think else "⚡极速"),
                        "lg_ver": anchored_logistics_ver,
                        "dt": round(plan_dt, 2),
                        "cache": cached_tok,
                        "updated_at": time.strftime("%H:%M:%S"),
                    },
                )
                if not dry_run:
                    wait_in_game = bool(is_game or is_foreground_game_process())
                    quiet_sec = 0.5 if wait_in_game else 0.3
                    sudden_tmo = 2.8 if wait_in_game else 2.2
                    settle_sec = 0.25 if wait_in_game else 0.15
                    if not is_reaction:
                        # 统一短静默+短守望（<=3.3s），绝不写死10s干等
                        quiet_end = time.monotonic() + quiet_sec
                        while time.monotonic() < quiet_end and not is_cancelled():
                            time.sleep(0.15)
                        if is_cancelled():
                            final_status = "preempted"
                            final_reason = "已被新的用户语音指令抢占取消"
                            break
                    watcher = self._screen_watcher or ScreenWatcher(
                        self._capturer, self._timeline or TimelineStore()
                    )
                    base_thumb = self._capturer.capture_fast_luma_thumb()
                    w_res = watcher.wait_for_sudden_change(
                        baseline_thumb=base_thumb,
                        timeout_sec=sudden_tmo,
                        sudden_mad_threshold=8.0,
                        moderate_mad_threshold=(2.2 if is_reaction else 5.5),
                        poll_interval_sec=0.025,
                        cancel_check=is_cancelled,
                    )
                    if w_res.get("cancelled"):
                        final_status = "preempted"
                        final_reason = "已被新的用户语音指令抢占取消"
                        break
                    is_sudden = bool(w_res.get("sudden"))
                    # 只有真正的抢点测试才切 512w；普通/游戏切屏加载永远保持 1920w 原生清晰度！
                    fast_reaction_next = is_reaction
                    if fast_reaction_next:
                        cap_w, cap_q = self._cfg.reaction_width, self._cfg.reaction_jpeg_quality
                    else:
                        cap_w, cap_q = self._cfg.planner_width, max(85, int(self._cfg.planner_jpeg_quality))
                    if w_res.get("changed") and not is_reaction and not is_cancelled():
                        settle_end = time.monotonic() + settle_sec
                        while time.monotonic() < settle_end and not is_cancelled():
                            time.sleep(0.15)
                        if is_cancelled():
                            final_status = "preempted"
                            final_reason = "已被新的用户语音指令抢占取消"
                            break
                    current_frame = self._capturer.capture_resized_jpeg(target_width=cap_w, quality=cap_q)
                    if not is_reaction and self._frame_mean_luma(current_frame.jpeg_bytes) < 18.0:
                        dark_deadline = time.monotonic() + 0.9
                        while time.monotonic() < dark_deadline and not is_cancelled():
                            time.sleep(0.25)
                            probe_fr = self._capturer.capture_resized_jpeg(target_width=cap_w, quality=cap_q)
                            if self._frame_mean_luma(probe_fr.jpeg_bytes) >= 18.0:
                                current_frame = probe_fr
                                break
                    frame_ts_us = self._now_rel_us()
                    consecutive_stale_aborts = 0
                    last_action_px = None
                    last_action_end_px = None
                    self._log(
                        f"[SuddenWatch] #{step_idx} sudden={is_sudden} mad={w_res.get('mad')} -> "
                        f"下帧({cap_w}w, stream={fast_reaction_next})"
                    )
                    wait_rec = {
                        "step": step_idx,
                        "action": "wait",
                        "op_type": "wait",
                        "current_screen": scr,
                        "planner_instruction": f"sudden_watch(mad={w_res.get('mad')})",
                        "screen_changed": bool(w_res.get("changed")),
                        "global_mad": w_res.get("mad"),
                        "executed": False,
                    }
                    history.append(wait_rec)
                    stage_records.append(wait_rec)
                    stage_turns_in_window += 1
                    self._task_fsm.on_host_feedback(
                        step_idx=step_idx,
                        screen=scr,
                        action="wait",
                        screen_changed=bool(w_res.get("changed")),
                        host_done=False,
                        host_why=why,
                    )
                    continue
                final_status = "completed"
                final_reason = why or "跳过过渡帧"
                break

            # 桌面透明矢量批注层协议：图形设计与坐标锚定彻底解耦（统一走 gui-plus 快狙击无点击精修），支持单次与跟屏持续引导
            if s_flag == "annotate":
                clear_flag = bool(step_json.get("clear", True))
                ann_mode = str(step_json.get("mode") or "once").strip().lower()
                raw_items = step_json.get("items")
                items_in = raw_items if isinstance(raw_items, list) else []
                normalized_items: list[dict[str, Any]] = []
                hd_frame = None

                for raw_it in items_in:
                    if not isinstance(raw_it, dict):
                        continue
                    item_out = dict(raw_it)
                    it_type = str(item_out.get("type") or "rounded_highlight").strip().lower()
                    bbox = item_out.get("bbox")
                    p_raw = item_out.get("p")
                    what_hint = str(item_out.get("what") or item_out.get("text") or "").strip()
                    needs_anchor = it_type in (
                        "rounded_highlight",
                        "circle",
                        "hand_ring",
                        "rect",
                        "underline",
                        "custom_svg",
                    )
                    if needs_anchor and what_hint and it_type != "custom_svg":
                        # 若批注目标就是“鼠标/指针/光标”，直接用 Win32 GetCursorPos 0ms 精确锚定，严禁发无光标图给 gui-plus 盲猜！
                        if any(k in what_hint for k in ("鼠标", "指针", "光标")):
                            cur_ann = get_cursor_info(current_frame.monitor)
                            item_out["p"] = [round(float(cur_ann["norm"][0]), 1), round(float(cur_ann["norm"][1]), 1)]
                            item_out["refined"] = True
                            normalized_items.append(item_out)
                            continue
                        # pixel 模式下若 DeepSeek 已经直接给出了精确像素坐标 p，直接换算归一化坐标 0ms 落图，不再多绕 gui-plus！
                        if isinstance(p_raw, (list, tuple)) and len(p_raw) >= 2:
                            n_pt = self._coord_to_norm(list(p_raw), current_frame)
                            item_out["p"] = [round(float(n_pt[0]), 1), round(float(n_pt[1]), 1)]
                            item_out["refined"] = True
                            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                                nb = self._bbox_to_norm(bbox, current_frame)
                                if nb:
                                    item_out["bbox"] = [round(v, 1) for v in nb]
                            normalized_items.append(item_out)
                            continue
                        crop_box = None
                        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                            nb = self._bbox_to_norm(bbox, current_frame)
                            crop_box = list(nb) if nb else list(bbox)
                        elif isinstance(p_raw, (list, tuple)) and len(p_raw) >= 2:
                            n_pt = self._coord_to_norm(list(p_raw), current_frame)
                            px_n, py_n = float(n_pt[0]), float(n_pt[1])
                            crop_box = [
                                max(0.0, px_n - 140.0),
                                max(0.0, py_n - 140.0),
                                min(1000.0, px_n + 140.0),
                                min(1000.0, py_n + 140.0),
                            ]
                        try:
                            if hd_frame is None:
                                hd_frame = self._capturer.capture_resized_jpeg(
                                    target_width=self._cfg.gui_width,
                                    quality=self._cfg.gui_jpeg_quality,
                                )
                            refine_out = self._gui_agent.execute_action_spec(
                                action_spec={
                                    "op_type": "left_click",
                                    "target_desc": what_hint,
                                    "gui_query": f"精确中心定位{what_hint}",
                                    "crop_bbox": crop_box,
                                },
                                frame=hd_frame,
                                timeline=self._timeline,
                                screen_watcher=self._screen_watcher,
                                epoch=epoch,
                                dry_run=True,  # 严禁真实点击桌面
                                step_idx=step_idx,
                                cancel_check=is_cancelled,
                            )
                            r_norm = refine_out.get("record", {}).get("norm_coordinate")
                            if isinstance(r_norm, (list, tuple)) and len(r_norm) >= 2:
                                item_out["p"] = [round(float(r_norm[0]), 1), round(float(r_norm[1]), 1)]
                                item_out["refined"] = True
                        except Exception as exc:
                            self._log(f"[Annotate] #{step_idx} 锚点精修回退粗坐标: {exc}")
                    else:
                        # 自由矢量图形（custom_svg / pen / arrow / rect / circle / textbox）：统一从截图像素换算为 0..1000 归一化坐标
                        if isinstance(p_raw, (list, tuple)) and len(p_raw) >= 2:
                            n_pt = self._coord_to_norm(list(p_raw), current_frame)
                            item_out["p"] = [round(float(n_pt[0]), 1), round(float(n_pt[1]), 1)]
                        p2_raw = item_out.get("p2")
                        if isinstance(p2_raw, (list, tuple)) and len(p2_raw) >= 2:
                            n_pt2 = self._coord_to_norm(list(p2_raw), current_frame)
                            item_out["p2"] = [round(float(n_pt2[0]), 1), round(float(n_pt2[1]), 1)]
                        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                            nb = self._bbox_to_norm(bbox, current_frame)
                            if nb:
                                item_out["bbox"] = [round(v, 1) for v in nb]
                        pts_raw = item_out.get("points")
                        if isinstance(pts_raw, list) and pts_raw:
                            norm_pts = []
                            for pt in pts_raw:
                                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                                    n_p = self._coord_to_norm(list(pt), current_frame)
                                    norm_pts.append([round(float(n_p[0]), 1), round(float(n_p[1]), 1)])
                            if norm_pts:
                                item_out["points"] = norm_pts
                    normalized_items.append(item_out)

                annotate_cmd = {
                    "clear": clear_flag,
                    "mode": ann_mode,
                    "items": normalized_items,
                    "reason": why or scr or "已在桌面完成透明批注",
                }
                last_annotate_cmd = annotate_cmd
                if self._on_annotate is not None:
                    try:
                        self._on_annotate(annotate_cmd)
                    except Exception as exc:
                        self._log(f"[Annotate] 回调透明覆盖层异常: {exc}")
                if normalized_items:
                    it0 = normalized_items[0]
                    anc_pt: Optional[list[int]] = None
                    if isinstance(it0.get("p"), (list, tuple)) and len(it0["p"]) >= 2:
                        anc_pt = self._coord_to_screen_px(list(it0["p"]), current_frame)
                    elif isinstance(it0.get("bbox"), (list, tuple)) and len(it0["bbox"]) >= 4:
                        b0 = it0["bbox"]
                        anc_pt = self._coord_to_screen_px(
                            [(float(b0[0]) + float(b0[2])) * 0.5, (float(b0[1]) + float(b0[3])) * 0.5],
                            current_frame,
                        )
                    if anc_pt is not None:
                        self._last_focus_anchor = {
                            "label": str(it0.get("text") or it0.get("what") or why or "标注点")[:20],
                            "coord": [int(anc_pt[0]), int(anc_pt[1])],
                            "screen": scr[:16],
                            "ts": time.monotonic(),
                        }

                if ann_mode == "follow" and not dry_run and step_idx < steps_limit and self._screen_watcher is not None:
                    pre_seq = self._screen_watcher.current_frame_seq()
                    if pre_seq == 0:
                        self._screen_watcher.push_snapshot(
                            current_frame.jpeg_bytes, current_frame.width, current_frame.height
                        )
                        pre_seq = self._screen_watcher.current_frame_seq()
                    self._log(
                        f"[Annotate:Follow] #{step_idx} 已绘制指引，等待用户操作触发界面稳态变化 (dt={plan_dt:.2f}s)..."
                    )
                    settle_info = self._screen_watcher.wait_for_settle(
                        pre_seq,
                        timeout_sec=18.0,
                        settle_sec=0.35,
                        cancel_check=is_cancelled,
                    )
                    if settle_info.get("cancelled"):
                        final_status = "preempted"
                        final_reason = "已被新的用户语音指令抢占取消"
                        break
                    next_frame = self._capturer.capture_resized_jpeg(
                        target_width=self._cfg.planner_width,
                        quality=self._cfg.planner_jpeg_quality,
                    )
                    diff_follow = compute_frame_diff(current_frame.jpeg_bytes, next_frame.jpeg_bytes)
                    changed_follow = bool(settle_info.get("changed")) or is_frame_changed(diff_follow)
                    if not changed_follow:
                        final_status = "success"
                        final_reason = f"{annotate_cmd['reason']}（等待用户后续操作超时，已保留指引）"
                        history.append(
                            {
                                "step": step_idx,
                                "action": "annotate_follow",
                                "op_type": "annotate",
                                "current_screen": scr,
                                "planner_instruction": f"annotate_follow({len(normalized_items)})",
                                "annotate_cmd": annotate_cmd,
                                "planner_latency_sec": round(plan_dt, 3),
                                "cached_tokens": cached_tok,
                                "executed": True,
                                "screen_changed": False,
                                "status": "success",
                                "reason": final_reason,
                            }
                        )
                        break

                    if self._dynamic_observer is not None:
                        try:
                            replay = self._screen_watcher.get_replay_frames(3)
                            pending_dynamic_obs = self._dynamic_observer(
                                f"用户刚按“{annotate_cmd['reason']}”指引操作了屏幕，请用一句不超过25字说明界面发生了什么变化？",
                                replay,
                            )
                        except Exception:
                            pending_dynamic_obs = ""

                    history.append(
                        {
                            "step": step_idx,
                            "action": "annotate_follow",
                            "op_type": "annotate",
                            "current_screen": scr,
                            "planner_instruction": f"annotate_follow({len(normalized_items)})",
                            "annotate_cmd": annotate_cmd,
                            "planner_latency_sec": round(plan_dt, 3),
                            "cached_tokens": cached_tok,
                            "executed": True,
                            "screen_changed": True,
                            "global_mad": diff_follow.get("global_mad"),
                            "micro_mad": diff_follow.get("micro_mad"),
                            "micro_changed_ratio": diff_follow.get("micro_changed_ratio"),
                        }
                    )
                    current_frame = next_frame
                    last_action_px = None
                    last_action_end_px = None
                    continue

                final_status = "success"
                final_reason = annotate_cmd["reason"]
                last_action = "annotate"
                self._log(
                    f"[Annotate] #{step_idx} mode={ann_mode} items={len(normalized_items)} clear={clear_flag} "
                    f"reason={final_reason} dt={plan_dt:.2f}s cache={cached_tok}"
                )
                history.append(
                    {
                        "step": step_idx,
                        "action": "annotate",
                        "op_type": "annotate",
                        "current_screen": scr,
                        "plan": plan_txt,
                        "planner_instruction": f"annotate({len(normalized_items)})",
                        "annotate_cmd": annotate_cmd,
                        "planner_latency_sec": round(plan_dt, 3),
                        "cached_tokens": cached_tok,
                        "executed": True,
                        "status": "success",
                        "reason": final_reason,
                    }
                )
                break

            # Coarse-to-Fine 结构化五要素委派 -> 局部裁切放大 + 降噪一句自然语言 -> gui-plus 精准执行
            if s_flag == "delegate":
                delegated_op = _ACTION_ALIAS.get(str(step_json.get("op") or "auto").strip().lower(), "auto")
                bbox = step_json.get("bbox")
                val = step_json.get("val") if isinstance(step_json.get("val"), dict) else {}
                # 滚动严禁委派给 gui-plus（省去 3.3s 像素级往返），直接降级为单跳直出 scroll！
                if delegated_op == "scroll":
                    if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                        cx = (float(bbox[0]) + float(bbox[2])) / 2.0
                        cy = (float(bbox[1]) + float(bbox[3])) / 2.0
                    else:
                        cx, cy = 500.0, 500.0
                    step_json = {
                        **step_json,
                        "s": "go",
                        "a": "scroll",
                        "p": [cx, cy],
                        "dir": val.get("dir", "down"),
                        "n": max(8, int(val.get("n") or 8)),
                        "t": str(step_json.get("what") or step_json.get("where") or "列表滚动"),
                    }
                    s_flag = "go"
                    self._log(f"[ScrollFastPath] #{step_idx} 拦截 scroll 委派，直接单跳滚动 p={[round(cx), round(cy)]} n={step_json['n']}")

            if s_flag == "delegate":
                delegated_op = _ACTION_ALIAS.get(str(step_json.get("op") or "auto").strip().lower(), "auto")
                where_d = str(step_json.get("where") or "").strip()
                what_d = str(step_json.get("what") or step_json.get("t") or "").strip()
                bbox = step_json.get("bbox")
                val = step_json.get("val") if isinstance(step_json.get("val"), dict) else {}
                clean_query = build_clean_gui_query(delegated_op, where_d, what_d, goal_text)

                self._log(
                    f"[Coarse->Fine] #{step_idx} {delegated_op} [Goal={tracked_goal!r} gd={goal_done_flag}] bbox={bbox} "
                    f"query={clean_query!r} dt={plan_dt:.2f}s cache={cached_tok}"
                )
                hd_frame = self._capturer.capture_resized_jpeg(
                    target_width=self._cfg.gui_width,
                    quality=self._cfg.gui_jpeg_quality,
                )
                bbox_norm = self._bbox_to_norm(bbox, current_frame)
                d_spec: dict[str, Any] = {
                    "op_type": delegated_op,
                    "target_desc": clean_query,
                    "gui_query": clean_query,
                    # drag 跨越起点与终点区域，严禁做局部裁切，改用全图 + 红框 Visual Prompting 引导 gui-plus 精准聚焦！
                    "crop_bbox": (None if delegated_op == "drag" else bbox_norm),
                    "visual_hint_bbox": (bbox_norm if delegated_op == "drag" else None),
                    "duration_ms": val.get("ms", 800),
                    "direction": val.get("dir", ""),
                    "amount": val.get("n", 5),
                    "text": val.get("text", ""),
                    "press_enter": bool(val.get("enter", False)),
                }
                d_out = self._gui_agent.execute_action_spec(
                    action_spec=d_spec,
                    frame=hd_frame,
                    timeline=self._timeline,
                    screen_watcher=self._screen_watcher,
                    epoch=epoch,
                    prev_step_record=history[-1] if history else None,
                    dry_run=dry_run,
                    step_idx=step_idx,
                    cancel_check=is_cancelled,
                )
                if d_out.get("preempted"):
                    final_status = "preempted"
                    final_reason = "已被新的用户语音指令抢占取消"
                    break
                d_rec = d_out["record"]
                d_rec["routed_to"] = "delegated_crop_gui" if d_rec.get("cropped") else "delegated_gui"
                d_rec["delegated_gui_plus"] = True
                d_rec["planner_latency_sec"] = round(plan_dt, 3)
                d_rec["cached_tokens"] = cached_tok
                d_rec["plan"] = plan_txt
                d_rec["planner_instruction"] = f"{d_rec.get('op_type')}({clean_query})"
                d_rec["planner_screen"] = scr
                history.append(d_rec)
                last_action = d_rec.get("action", last_action)
                if dry_run:
                    final_status = "completed"
                    final_reason = f"局部裁切委派GUI-Plus成功：{d_rec.get('action')} {d_rec.get('pixel_coordinate')}"
                    break
                if d_out.get("blocked_toggle"):
                    final_status = "completed"
                    final_reason = f"当前界面（{scr}）已变化，阻止重复操作"
                    break
                current_frame = self._capturer.capture_resized_jpeg(
                    target_width=self._cfg.planner_width,
                    quality=self._cfg.planner_jpeg_quality,
                )
                continue

            raw_a = str(step_json.get("a") or "click").strip().lower()
            op_type = _ACTION_ALIAS.get(raw_a, "left_click")
            seq_list = step_json.get("seq") if isinstance(step_json.get("seq"), list) else []
            # 半句预测安全硬护栏：仅提到对象（如“这个方块”）未说打开/点击动作时，只移鼠标悬停、绝不误点！
            if (
                speculative
                and not seq_list
                and op_type in ("left_click", "double_click", "right_click")
                and not any(k in goal_text for k in ("打开", "点开", "点击", "颜色", "改", "调", "设置", "展开"))
            ):
                op_type = "mouse_move"
                self._log(f"[SpeculativeGuard] #{step_idx} 半句仅识别到目标对象，安全降级为 mouse_move 悬停不点击")
            p = step_json.get("p")
            p2 = step_json.get("p2")
            t_desc = str(
                step_json.get("t") or step_json.get("app") or step_json.get("text") or step_json.get("dir") or ""
            ).strip()
            px_preview: Optional[list[int]] = None
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                px_x, px_y = self._coord_to_screen_px(list(p), current_frame)
                px_preview = [px_x, px_y]
            px_preview2: Optional[list[int]] = None
            if isinstance(p2, (list, tuple)) and len(p2) >= 2:
                px_x2, px_y2 = self._coord_to_screen_px(list(p2), current_frame)
                px_preview2 = [px_x2, px_y2]

            # 实时检测前台是否已进入游戏对局（用于确定 smooth_ms 与 Game Fast Loop）
            in_game_now = bool(is_game or is_foreground_game_process())

            coord_log = (
                _format_seq_summary(seq_list)
                if seq_list
                else (
                    f"{px_preview}->{px_preview2}"
                    if (op_type == "drag" and px_preview is not None and px_preview2 is not None)
                    else (px_preview or step_json.get("k"))
                )
            )
            self._log(
                f"[FastBrain] #{step_idx} {('seq(' + str(len(seq_list)) + ')') if seq_list else op_type} "
                f"p={coord_log} "
                f"{('ms=' + str(step_json.get('ms')) + ' ') if op_type == 'long_press' else ''}"
                f"{('level=' + str(step_json.get('level')) + ' ') if op_type == 'volume' and step_json.get('level') is not None else ''}"
                f"{('[Think=' + repr(think_txt) + '] ') if think_txt else ''}"
                f"[Goal={tracked_goal!r} gd={goal_done_flag}] "
                f"[{scr}] {t_desc!r} dt={plan_dt:.2f}s cache={cached_tok} lg=v{anchored_logistics_ver}"
            )
            self._emit_debug(
                "host",
                {
                    "step": step_idx,
                    "action": (f"seq({len(seq_list)})" if seq_list else op_type),
                    "target": (t_desc or (coord_log if seq_list else "") or str(step_json.get("k") or "")),
                    "coord": px_preview,
                    "coord_end": (px_preview2 if op_type == "drag" else None),
                    "think": think_txt,
                    "goal": tracked_goal,
                    "screen": scr,
                    "think_mode": ("🧠轻思考" if use_short_think else "⚡极速"),
                    "lg_ver": anchored_logistics_ver,
                    "dt": round(plan_dt, 2),
                    "cache": cached_tok,
                    "updated_at": time.strftime("%H:%M:%S"),
                },
            )

            if dry_run:
                history.append(
                    {
                        "step": step_idx,
                        "action": op_type,
                        "op_type": op_type,
                        "current_screen": scr,
                        "ui": ui_analysis,
                        "planner_screen": scr,
                        "plan": plan_txt,
                        "planner_instruction": f"{op_type}({t_desc or step_json.get('k')})",
                        "norm_coordinate": p,
                        "pixel_coordinate": px_preview,
                        "ms": step_json.get("ms"),
                        "level": step_json.get("level"),
                        "text": step_json.get("text"),
                        "keys": step_json.get("k"),
                        "planner_latency_sec": round(plan_dt, 3),
                        "cached_tokens": cached_tok,
                        "executed": False,
                        "fallback_gui_plus": False,
                    }
                )
                last_action = op_type
                final_status = "completed"
                final_reason = f"定位成功：{scr} -> {op_type}({px_preview or step_json.get('k')})"
                break

            if early_state["fired"]:
                # 流式早停已经落地点击：零重复点击，快速抓帧验收进入下一轮
                time.sleep(0.18)
                next_frame = self._capturer.capture_resized_jpeg(
                    target_width=self._cfg.planner_width,
                    quality=self._cfg.planner_jpeg_quality,
                )
                diff_info = compute_frame_diff(
                    current_frame.jpeg_bytes,
                    next_frame.jpeg_bytes,
                    norm_coord=early_state["norm_p"],
                )
                screen_changed = is_frame_changed(diff_info)
                if self._timeline is not None:
                    self._timeline.end_ai_action_window()
                    self._timeline.append(
                        "action_settled",
                        "ai_action",
                        {
                            "action_id": early_state["action_id"],
                            "op_type": early_state["op_type"],
                            "changed": screen_changed,
                            "global_mad": diff_info.get("global_mad"),
                            "early": True,
                        },
                    )
                px_used = early_state["px"]
                op_type = str(early_state["op_type"] or op_type)
                fast_reaction_next = False
            else:
                exec_res = self._execute_local_fast(
                    op_type=op_type,
                    step_json=step_json,
                    frame=current_frame,
                    epoch=epoch,
                    step_idx=step_idx,
                    cancel_check=is_cancelled,
                    memo_items=memo_items,
                    smooth_ms=(0 if is_reaction else (40 if in_game_now else 80)),
                    fast_game_mode=in_game_now,
                    frame_ts_us=frame_ts_us,
                    plan_frame_seq=frame_seq_at_capture,
                    allow_freshness_abort=(not fast_reaction_next and consecutive_stale_aborts < 1),
                    plan_fg_hwnd=plan_fg_hwnd,
                )
                if exec_res.get("preempted"):
                    final_status = "preempted"
                    final_reason = "已被新的用户语音指令抢占取消"
                    break
                if exec_res.get("stale_aborted"):
                    consecutive_stale_aborts += 1
                    self._log(
                        f"[FreshnessGuard] #{step_idx} 拦截过期指令({exec_res.get('stale_reason')}) -> 换用新鲜帧重规划"
                    )
                    current_frame = exec_res.get("fresh_frame") or current_frame
                    frame_ts_us = int(exec_res.get("fresh_ts_us") or self._now_rel_us())
                    last_action_px = None
                    last_action_end_px = None
                    continue

                consecutive_stale_aborts = 0
                screen_changed = exec_res["screen_changed"]
                diff_info = exec_res["diff_info"]
                px_used = exec_res["pixel_coordinate"]
                next_frame = exec_res["next_frame"]
                fast_reaction_next = is_reaction
                exec_warning = exec_res.get("warning")
                exec_post_note = exec_res.get("post_note")
                frame_ts_us = int(exec_res.get("post_frame_ts_us") or self._now_rel_us())
            if early_state["fired"]:
                exec_warning = None
                exec_post_note = None

            # 彻底取消绕过大脑的盲目补枪：变化存疑时由 Ring Buffer + Realtime 吐出动态过程实录交回大脑自主判断
            if (
                (not screen_changed or float(diff_info.get("global_mad", 0.0)) < 1.2)
                and self._dynamic_observer is not None
                and self._screen_watcher is not None
                and not is_cancelled()
            ):
                try:
                    replay = self._screen_watcher.get_replay_frames(3)
                    pending_dynamic_obs = self._dynamic_observer(
                        f"刚才执行了 {op_type}({t_desc or goal_text})，请对比前后帧用不超过25字说明界面或目标按钮（如暂停/播放/勾选/弹窗）是否已变化及变化内容。",
                        replay,
                    )
                    if prev_h.get("frame_ts_us") and prev_h.get("cmd_start_us"):
                        fb_lines.append(
                            f"[微秒因果对齐: 决策帧={prev_h.get('frame_ts_us')}us -> "
                            f"执行={prev_h.get('cmd_start_us')}..{prev_h.get('cmd_end_us')}us"
                            f"(新鲜度{prev_h.get('freshness_ms', 0)}ms, 批处理={prev_h.get('batch_count', 1)}步) -> "
                            f"验收帧={prev_h.get('post_frame_ts_us')}us]"
                        )
                    if pending_dynamic_obs:
                        self._log(f"[DynamicObs] #{step_idx} {pending_dynamic_obs}")
                except Exception:
                    pending_dynamic_obs = ""

            rec = {
                "step": step_idx,
                "action": op_type,
                "op_type": op_type,
                "current_screen": scr,
                "planner_screen": scr,
                "plan": plan_txt,
                "planner_instruction": f"{op_type}({t_desc or step_json.get('k')})",
                "norm_coordinate": p,
                "pixel_coordinate": px_used,
                "text": step_json.get("text"),
                "keys": step_json.get("k"),
                "planner_latency_sec": round(plan_dt, 3),
                "cached_tokens": cached_tok,
                "executed": True,
                "screen_changed": screen_changed,
                "global_mad": diff_info.get("global_mad"),
                "local_mad": diff_info.get("local_mad"),
                "micro_mad": diff_info.get("micro_mad"),
                "micro_changed_ratio": diff_info.get("micro_changed_ratio"),
                "early_clicked": early_state["fired"],
                "early_latency_sec": round(early_dt, 3) if early_dt is not None else None,
                "frame_ts_us": exec_res.get("frame_ts_us", frame_ts_us) if not early_state["fired"] else frame_ts_us,
                "cmd_start_us": exec_res.get("cmd_start_us", 0) if not early_state["fired"] else 0,
                "cmd_end_us": exec_res.get("cmd_end_us", 0) if not early_state["fired"] else 0,
                "post_frame_ts_us": exec_res.get("post_frame_ts_us", 0) if not early_state["fired"] else 0,
                "freshness_ms": exec_res.get("freshness_ms", 0.0) if not early_state["fired"] else 0.0,
                "batch_count": exec_res.get("batch_count", 1) if not early_state["fired"] else 1,
                "warning": exec_warning,
                "post_note": exec_post_note,
                "tracked_goal": tracked_goal,
                "goal_done": goal_done_flag,
                "fallback_gui_plus": False,
            }
            history.append(rec)
            stage_records.append(rec)
            stage_turns_in_window += 1
            last_action = op_type
            # 记录上步真实落点，供下一帧渲染红白十字准星做视觉坐标自校准
            if op_type in ("left_click", "double_click", "right_click", "long_press", "mouse_move") and px_used is not None:
                self._last_focus_anchor = {
                    "label": (t_desc or op_type)[:20],
                    "coord": [int(px_used[0]), int(px_used[1])],
                    "screen": scr[:16],
                    "ts": time.monotonic(),
                }
            if op_type in ("left_click", "double_click", "right_click", "long_press") and px_used is not None:
                last_action_px = _screen_px_to_frame_px(px_used, current_frame)
                last_action_end_px = None
            elif (
                op_type == "drag"
                and isinstance(p, (list, tuple))
                and len(p) >= 2
                and isinstance(step_json.get("p2"), (list, tuple))
                and len(step_json.get("p2")) >= 2
            ):
                sp_px = self._coord_to_screen_px(list(p), current_frame)
                ep_px = self._coord_to_screen_px(list(step_json.get("p2")), current_frame)
                last_action_px = _screen_px_to_frame_px(sp_px, current_frame)
                last_action_end_px = _screen_px_to_frame_px(ep_px, current_frame)
                if sp_px is not None:
                    self._last_focus_anchor = {
                        "label": (t_desc or "drag")[:20],
                        "coord": [int(sp_px[0]), int(sp_px[1])],
                        "screen": scr[:16],
                        "ts": time.monotonic(),
                    }
            else:
                last_action_px = None
                last_action_end_px = None
            if self._timeline is not None:
                self._timeline.update_blackboard(
                    goal=resolved_goal or core_goal,
                    status="acting",
                    screen=scr,
                    last_step=f"#{step_idx} {op_type}({t_desc or step_json.get('k')})",
                )

            if len(history) >= 2:
                prev, curr = history[-2], history[-1]
                # 1) 同位 drag 死循环保护 + 同点连点 3 次 / A<->B 乒乓死循环检测
                p_prev = prev.get("pixel_coordinate")
                p_curr = curr.get("pixel_coordinate")
                same_drag_loop = (
                    op_type == "drag"
                    and prev.get("op_type") == "drag"
                    and isinstance(p_prev, (list, tuple))
                    and isinstance(p_curr, (list, tuple))
                    and (abs(p_prev[0] - p_curr[0]) + abs(p_prev[1] - p_curr[1])) <= 45
                )
                def _near_pt(a, b, tol=45) -> bool:
                    return (
                        isinstance(a, (list, tuple))
                        and isinstance(b, (list, tuple))
                        and len(a) >= 2
                        and len(b) >= 2
                        and (abs(a[0] - b[0]) + abs(a[1] - b[1])) <= tol
                    )
                same_click_3x = (
                    len(history) >= 3
                    and op_type in ("left_click", "right_click", "double_click")
                    and history[-2].get("op_type") == op_type
                    and history[-3].get("op_type") == op_type
                    and _near_pt(p_curr, history[-2].get("pixel_coordinate"))
                    and _near_pt(p_curr, history[-3].get("pixel_coordinate"))
                )
                pingpong_loop = (
                    len(history) >= 4
                    and op_type in ("left_click", "right_click")
                    and _near_pt(history[-1].get("pixel_coordinate"), history[-3].get("pixel_coordinate"))
                    and _near_pt(history[-2].get("pixel_coordinate"), history[-4].get("pixel_coordinate"))
                    and not _near_pt(history[-1].get("pixel_coordinate"), history[-2].get("pixel_coordinate"))
                )
                loop_kind = (
                    "同位拖拽"
                    if same_drag_loop
                    else ("同点连点3次" if same_click_3x else ("两点乒乓死循环" if pingpong_loop else ""))
                )
            else:
                prev = None
                curr = history[-1]
                p_curr = curr.get("pixel_coordinate")
                loop_kind = ""

            fsm_after = self._task_fsm.on_host_feedback(
                step_idx=step_idx,
                screen=scr,
                action=op_type,
                screen_changed=bool(screen_changed),
                host_done=False,
                host_why=think_txt or t_desc,
                loop_detected=loop_kind,
            )
            self._emit_debug(
                "fsm",
                {
                    "goal": fsm_after.root_goal,
                    "mode": fsm_after.task_mode,
                    "phase": fsm_after.phase,
                    "screen": fsm_after.screen,
                    "directive": fsm_after.directive,
                    "updated_at": time.strftime("%H:%M:%S"),
                },
            )

            if prev is not None:
                if loop_kind and self._coach_agent is not None and not dry_run:
                    self._log(f"[FastBrain->Coach] #{step_idx} 检测到{loop_kind} {p_curr}，立刻呼救 CoachAgent 把关纠偏...")
                    fg_dl = get_foreground_window_info()
                    ak_dl = normalize_app_key(fg_dl.get("exe", ""), fg_dl.get("title", ""))
                    dl_b64, _ = _prepare_visual_b64(next_frame)
                    self._coach_agent.analyze_sync(
                        app_key=ak_dl,
                        exe=fg_dl.get("exe", ""),
                        title=fg_dl.get("title", ""),
                        goal_text=core_goal,
                        frame_b64=dl_b64,
                        stalled_reason=f"检测到{loop_kind}（坐标 {p_curr} 反复无效），请检查是否坐标偏移（如3D模型需瞄准脚底偏下）、是否看错区域或遗漏前置步骤，给出新的操作方式与必做清单！",
                    )
                    curr["post_note"] = self._coach_agent.consume_fresh_strategy(ak_dl) or f"{loop_kind}无效，请换坐标或改用其他操作方式！"
                elif (
                    self._coach_agent is not None
                    and not dry_run
                    and step_idx % 5 == 0
                ):
                    # 全程把关定期复核：若 CoachAgent 已启动督导当前软件，每 5 步后台无阻塞巡检一次全局（漏捡法球/高星未上阵/合成）
                    fg_sup = get_foreground_window_info()
                    ak_sup = normalize_app_key(fg_sup.get("exe", ""), fg_sup.get("title", ""))
                    if self._coach_agent.is_supervising(ak_sup):
                        sup_b64, _ = _prepare_visual_b64(next_frame)
                        self._coach_agent.request_guidance_async(
                            app_key=ak_sup,
                            exe=fg_sup.get("exe", ""),
                            title=fg_sup.get("title", ""),
                            goal_text=core_goal,
                            frame_b64=sup_b64,
                            stalled_reason="每5步定期全程把关巡检：请核对地上有无漏捡法球/金币、备战席有无高星棋子未上阵、商店有无合成，更新下一步 checklist",
                            cooldown_sec=8.0,
                        )
                elif prev.get("executed") and prev.get("screen_changed") is False and curr.get("screen_changed") is False:
                    stall_limit = 6 if fsm_after.task_mode == "continuous_loop" else 4
                    if fsm_after.consecutive_no_change >= stall_limit:
                        final_status = "stalled"
                        final_reason = f"连续{fsm_after.consecutive_no_change}步执行均无画面变化，已自动停止"
                        self._log(f"[FastBrain] 熔断: {final_reason}")
                        if self._coach_agent is not None and not dry_run:
                            fg_st = get_foreground_window_info()
                            ak_st = normalize_app_key(fg_st.get("exe", ""), fg_st.get("title", ""))
                            self._coach_agent.request_guidance_async(
                                app_key=ak_st,
                                exe=fg_st.get("exe", ""),
                                title=fg_st.get("title", ""),
                                goal_text=core_goal,
                                frame_b64=next_frame.jpeg_b64,
                                stalled_reason=final_reason,
                            )
                        break
                    else:
                        next_step_short_think = True
                        curr["post_note"] = curr.get("post_note") or (
                            "【状态机1·ROLLBACK】：连续无变化，下拍已为你开启轻度思考，请冷静换坐标/换交互方式，或主动呼叫 call_logistics！"
                        )

            # 单步确定性动作免二次云端验收：oneshot 且主机自标 gd=True 且本地视觉实证已变屏
            if (
                not dry_run
                and not speculative
                and not is_continuous
                and goal_done_flag is True
                and screen_changed is True
                and not exec_warning
                and not seq_list
                and not _is_fine_detail_goal(core_goal)
                and op_type in ("left_click", "double_click", "hotkey", "volume", "write_txt", "copy_text")
                and not self._is_contradictory_done_reason(think_txt)
            ):
                fast_reason = f"已执行{t_desc or op_type}并生效"
                self._task_fsm.on_host_feedback(
                    step_idx=step_idx,
                    screen=scr,
                    action=op_type,
                    screen_changed=True,
                    host_done=True,
                    host_why=fast_reason,
                )
                final_status = "success"
                final_reason = fast_reason
                self._log(
                    f"[FastExit] #{step_idx} gd=True + 画面已变化 -> 极速收工 ({final_reason})"
                )
                break

            current_frame = next_frame
        else:
            if steps_limit > 1:
                final_status = "max_steps_reached"
                final_reason = f"已执行满 {steps_limit} 步上限"

        overall_ok = final_status in ("success", "completed")
        final_screen_state = final_reason or last_screen
        if not dry_run:
            if speculative:
                self._active_goal = resolved_goal or goal_text
                self._active_goal_done = False
            elif final_status in ("success", "need_user", "failure") or (
                not is_continuous and final_status in ("completed", "stalled", "max_steps_reached")
            ):
                self._active_goal = ""
                self._active_goal_done = True
            else:
                self._active_goal = resolved_goal or core_goal
                self._active_goal_done = False
            mem_status = "interrupted" if final_status == "preempted" else final_status
            self.remember_task(goal_text, mem_status, last_screen, final_reason)

        trace_summary = " -> ".join(
            f"#{h['step']} [{h.get('current_screen') or '-'}] "
            f"{h.get('planner_instruction') or h['action']}"
            f"{'(裁切狙击)' if h.get('cropped') else '(兜底)' if h.get('fallback_gui_plus') else ''}"
            f"({'变' if h.get('screen_changed') else '未变' if h.get('executed') else '终'})"
            for h in history
        )
        if self._timeline is not None:
            self._timeline.append(
                "task_finished",
                "planner",
                {"status": final_status, "reason": final_reason, "epoch": epoch},
            )
        return {
            "ok": overall_ok,
            "status": final_status,
            "reason": final_reason,
            "current_screen": last_screen,
            "plan": last_plan,
            "final_screen_state": final_screen_state,
            "planner_model": self._cfg.planner_model,
            "total_cached_tokens": total_cached_tokens,
            "session_memory_count": len(self._session_memory),
            "goal": goal_text,
            "primary_goal": core_goal,
            "resolved_goal": resolved_goal,
            "goal_done": bool(final_status == "success"),
            "task_mode": self._task_fsm.get_snapshot().task_mode,
            "fsm_directive": self._task_fsm.get_snapshot().directive,
            "instruction": instruction,
            "dry_run": dry_run,
            "last_action": last_action,
            "annotate_cmd": last_annotate_cmd,
            "trace_summary": trace_summary,
            "steps": history,
        }
