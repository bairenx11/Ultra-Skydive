# -*- coding: utf-8 -*-
"""System 2 带思考的指导 Agent（CoachAgent）：按需异步分析陌生软件/游戏界面、生成操作指南与战略链路，并持久化到 app_guides.json。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time
from typing import Any, Callable, Optional

from openai import OpenAI

from .config import SkydiveConfig

COACH_SYSTEM_PROMPT = """你是 Skydive 桌面代理的 System 2 战略总指挥与全程把关质检官（CoachAgent，开启深度思考模式）。
一旦你启动介入某个复杂任务或游戏，你就要在幕后全程把关：把操作方式、界面分区、整体执行思路理得清清楚楚，绝不让底层的 System 1 快执行器（qwen3.8-flash）漏掉关键操作或原地死循环！

【全程把关核心职责】：
1. 若当前是策略/自走棋游戏（如云顶之弈），每回合准备阶段必须按以下硬优先级巡检画面并写入 checklist：
   - 优先级1：地上是否有掉落的法球/金币未拾取？（必须先右键法球/金币脚底阴影落点全部捡完）
   - 优先级2：备战席（商店上方一排）是否有高星/三星/强力棋子没上阵？当前人口是否未满？（必须先上阵）
   - 优先级3：商店里是否有可合成2星/3星的关键棋子？经济充裕时是否应升人口？
   - 优先级4：确认以上全部处理完毕后，才允许点击战斗按钮！
2. 游戏对局中严禁让执行器写 TXT 记事本挡住游戏画面（除非用户明确要求写文件）。
3. 若发现执行器坐标偏上/偏左或在两点间乒乓死循环，必须在 correction 中直接指出偏移修正方向或替代操作方式（如3D法球/棋子应瞄准脚底阴影偏下25~40px，卖棋子可悬停按E）。

请深度思考后，严格只输出一行合法 JSON（禁止 Markdown 代码块或多余解释）：
{
  "app_name": "软件或游戏中文名<=16字",
  "overall_goal": "清晰明确的总体最终目标与完成标志<=30字",
  "execution_plan": "整体分阶段执行思路与涉及各界面/软件的操作衔接<=90字",
  "layout": "用0..1000大致坐标区间标明当前界面核心功能区<=90字",
  "controls": "当前软件最稳妥的鼠标/键鼠操作思路（含3D落点校准与快捷键技巧）<=90字",
  "checklist": ["1.当前最优先必做项", "2.次优先必做项", "3.第三项"],
  "correction": "针对卡壳/坐标偏移/漏做项的一句直接纠偏指令（无问题留空）<=50字",
  "user_tip": "如果用户刚才口头纠正或传授了经验，提炼为1句永久技巧，否则留空字符串"
}"""


def normalize_app_key(exe: str, title: str) -> str:
    """根据前台进程名与窗口标题生成稳定的软件记忆键。"""
    e = (exe or "").strip().lower()
    t = (title or "").strip().lower()
    if "云顶" in t or "teamfight" in t or "tft" in t:
        return "tft_game"
    if "league of legends" in e or "leagueclient" in e or "英雄联盟" in t:
        return "league_of_legends"
    if e:
        return e
    if t:
        return t[:32]
    return "desktop_generic"


def should_wake_coach(goal_text: str, app_key: str, has_cached_guide: bool, stalled: bool = False) -> bool:
    """判断是否需要后台异步唤醒 System 2 指导大脑（不阻塞 System 1）。"""
    if stalled:
        return True
    if not app_key or app_key in ("explorer.exe", "desktop_generic", "searchhost.exe", "shellexperiencehost.exe"):
        return False
    # 首次进入陌生软件/游戏，必须后台生成一次操作手册并缓存
    if not has_cached_guide:
        return True
    t = (goal_text or "").lower()
    # 复杂策略/教学/纠偏/长任务时唤醒指导大脑刷新策略链路
    complex_hints = (
        "怎么玩",
        "高手",
        "阵容",
        "策略",
        "教学",
        "操作说明",
        "整理",
        "搜集",
        "收集",
        "不是",
        "不对",
        "错了",
        "按住",
        "备战",
        "棋盘",
        "第几排",
        "连招",
        "训练模式",
        "剪辑",
        "修图",
    )
    return any(k in t for k in complex_hints)


class CoachAgent:
    """带思考（enable_thinking=True）的异步指导 Agent + 本地持久软件记忆库。"""

    def __init__(
        self,
        config: SkydiveConfig,
        memory_path: Optional[Path] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._cfg = config
        self._on_log = on_log
        self._memory_path = memory_path or (Path(__file__).resolve().parent / "memory" / "app_guides.json")
        self._lock = threading.Lock()
        self._guides: dict[str, dict[str, Any]] = {}
        self._fresh_strategy: dict[str, str] = {}
        self._supervising_apps: set[str] = set()
        self._inflight: dict[str, float] = {}
        # Append-Only 多轮思考会话上下文：保证 Thinking 模型连续记忆并稳定命中 Prefix Cache
        self._conv_lock = threading.Lock()
        self._conv_messages: list[dict[str, Any]] = [{"role": "system", "content": COACH_SYSTEM_PROMPT}]
        self._conv_goal: str = ""
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="coach-think")
        self._client = OpenAI(
            api_key=self._cfg.api_key,
            base_url=self._cfg.dashscope_base_url,
            timeout=max(25.0, float(self._cfg.planner_timeout_sec)),
        )
        self._load_memory()

    def _log(self, msg: str) -> None:
        if self._on_log:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def _load_memory(self) -> None:
        try:
            if self._memory_path.exists():
                raw = json.loads(self._memory_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._guides = raw
        except Exception:
            self._guides = {}

    def _save_memory(self) -> None:
        try:
            self._memory_path.parent.mkdir(parents=True, exist_ok=True)
            self._memory_path.write_text(
                json.dumps(self._guides, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def has_guide(self, app_key: str) -> bool:
        with self._lock:
            return app_key in self._guides

    def is_supervising(self, app_key: str) -> bool:
        with self._lock:
            return app_key in self._supervising_apps

    def stop_supervising(self, app_key: Optional[str] = None) -> None:
        with self._lock:
            if app_key:
                self._supervising_apps.discard(app_key)
            else:
                self._supervising_apps.clear()

    def get_guide(self, app_key: str) -> Optional[dict[str, Any]]:
        with self._lock:
            g = self._guides.get(app_key)
            return dict(g) if isinstance(g, dict) else None

    def format_guide_for_brain(self, app_key: str) -> str:
        """0ms 读取本地持久化的软件操作指南，供 System 1 (3.8-flash) 直接使用。"""
        g = self.get_guide(app_key)
        if not g:
            return ""
        lines = [f"【指导大脑记忆本 · {g.get('app_name') or app_key}】："]
        if g.get("layout"):
            lines.append(f"- 界面分区：{g['layout']}")
        if g.get("controls"):
            lines.append(f"- 操作法则：{g['controls']}")
        tips = g.get("user_tips") or []
        if tips:
            lines.append("- 用户纠偏经验：" + "；".join(str(x) for x in tips[-4:]))
        return "\n".join(lines)

    def consume_fresh_strategy(self, app_key: str) -> str:
        """取出后台 CoachAgent 刚刚思考完的新策略与指南（一次性消费，热注入到 3.8-flash 下一帧）。"""
        with self._lock:
            return self._fresh_strategy.pop(app_key, "")

    @staticmethod
    def _parse_json(raw: str) -> Optional[dict[str, Any]]:
        s = (raw or "").strip()
        if not s:
            return None
        if s.startswith("```"):
            lines = [ln for ln in s.splitlines() if not ln.strip().startswith("```")]
            s = "\n".join(lines).strip()
        start = s.find("{")
        end = s.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            obj = json.loads(s[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None

    def reset_session(self) -> None:
        """开启全新无关任务或用户叫停时重置 Thinking 多轮上下文（持久记忆本 app_guides.json 保留）。"""
        with self._conv_lock:
            self._conv_messages = [{"role": "system", "content": COACH_SYSTEM_PROMPT}]
            self._conv_goal = ""
        with self._lock:
            self._fresh_strategy.clear()

    def analyze_sync(
        self,
        app_key: str,
        exe: str,
        title: str,
        goal_text: str,
        frame_b64: str,
        stalled_reason: str = "",
        reset_conv: bool = False,
        epoch_check: Optional[Callable[[], bool]] = None,
    ) -> Optional[dict[str, Any]]:
        """Append-Only 多轮带思考分析：保持完整上下文记忆并命中百炼 Prefix Cache，大幅加速后续呼救。"""
        t0 = time.perf_counter()
        existing = self.get_guide(app_key)

        with self._conv_lock:
            if reset_conv or len(self._conv_messages) > 13:
                self._conv_messages = [{"role": "system", "content": COACH_SYSTEM_PROMPT}]
                self._conv_goal = goal_text
            is_first_turn = len(self._conv_messages) == 1
            if is_first_turn:
                u_lines = [
                    f"【用户确切任务】：{goal_text}",
                    f"【当前前台】：进程={exe or '未知'} | 标题={title or '未知'}",
                ]
                if existing:
                    u_lines.append(f"【本地持久软件记忆】：{json.dumps(existing, ensure_ascii=False)}")
                if stalled_reason:
                    u_lines.append(f"【需要重点解决的问题】：{stalled_reason}")
                u_lines.append("请结合最新截图，深度思考后输出一行战略指导 JSON（明确总体目标、执行思路、界面分区与操作思路）。")
            else:
                u_lines = [
                    f"【后续追加/呼救反馈】：前台={exe or '未知'}({title or '未知'}) | 当前目标={goal_text}",
                ]
                if stalled_reason:
                    u_lines.append(f"【3.8-flash 遇到的问题/卡点】：{stalled_reason}")
                u_lines.append("请结合前序上下文与这张最新截图，直接调整方向或更新必做清单，输出一行指导 JSON。")

            self._conv_messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{frame_b64}"}},
                        {"type": "text", "text": "\n".join(u_lines)},
                    ],
                }
            )
            messages_snapshot = list(self._conv_messages)

        resp = self._client.chat.completions.create(
            model=self._cfg.planner_model,
            messages=messages_snapshot,
            temperature=0.2,
            max_tokens=560,
            extra_body={"enable_thinking": True, "thinking_budget": 180},
        )
        raw = (resp.choices[0].message.content or "").strip()
        if epoch_check is not None and not epoch_check():
            return None
        cached_tok = 0
        try:
            usage = getattr(resp, "usage", None)
            details = getattr(usage, "prompt_tokens_details", None)
            if details is not None:
                cached_tok = int(getattr(details, "cached_tokens", 0) or 0)
        except Exception:
            cached_tok = 0

        with self._conv_lock:
            self._conv_messages.append({"role": "assistant", "content": raw})

        parsed = self._parse_json(raw)
        dt = time.perf_counter() - t0
        if not parsed:
            self._log(f"[CoachAgent] 思考输出解析失败 ({dt:.2f}s cache={cached_tok}): {raw[:80]}")
            return None

        with self._lock:
            self._supervising_apps.add(app_key)
            old = self._guides.get(app_key) or {}
            tips = list(old.get("user_tips") or [])
            new_tip = str(parsed.get("user_tip") or "").strip()
            if new_tip and new_tip not in tips:
                tips.append(new_tip)
                tips = tips[-6:]
            checklist_raw = parsed.get("checklist")
            checklist = (
                [str(x).strip() for x in checklist_raw if str(x).strip()][:5]
                if isinstance(checklist_raw, list)
                else []
            )
            overall_goal = str(parsed.get("overall_goal") or "").strip()
            exec_plan = str(parsed.get("execution_plan") or parsed.get("strategy") or "").strip()
            correction = str(parsed.get("correction") or "").strip()
            merged = {
                "app_name": str(parsed.get("app_name") or old.get("app_name") or app_key).strip(),
                "layout": str(parsed.get("layout") or old.get("layout") or "").strip(),
                "controls": str(parsed.get("controls") or old.get("controls") or "").strip(),
                "user_tips": tips,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._guides[app_key] = merged
            self._save_memory()

            strat_lines = [f"【CoachAgent(并行思考总指挥)最新蓝图 · {merged['app_name']}】："]
            if overall_goal:
                strat_lines.append(f"- 总体目标：{overall_goal}")
            if exec_plan:
                strat_lines.append(f"- 执行思路：{exec_plan}")
            if merged["layout"]:
                strat_lines.append(f"- 界面分区：{merged['layout']}")
            if merged["controls"]:
                strat_lines.append(f"- 操作思路：{merged['controls']}")
            if checklist:
                strat_lines.append("- 必做清单（按序清空）：" + " -> ".join(checklist))
            if correction:
                strat_lines.append(f"- 立即纠偏：{correction}")
            if tips:
                strat_lines.append("- 历史纠偏经验：" + "；".join(tips[-3:]))
            self._fresh_strategy[app_key] = "\n".join(strat_lines)

        summary_txt = exec_plan or (" | ".join(checklist[:3]) if checklist else merged["controls"])
        self._log(
            f"[CoachAgent把关] [{merged['app_name']}] (thinking dt={dt:.2f}s cache={cached_tok}): {str(summary_txt)[:80]}"
            + (f" | 纠偏={correction[:40]}" if correction else "")
        )
        return parsed

    def start_parallel_plan(
        self,
        app_key: str,
        exe: str,
        title: str,
        goal_text: str,
        frame_b64: str,
        reset_conv: bool = False,
        epoch_check: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """与 3.8-flash 并行起跑：用户下达确切任务后立刻在后台同步思考总目标与操作思路，零阻塞执行速度。"""
        def _job() -> None:
            try:
                self.analyze_sync(
                    app_key=app_key,
                    exe=exe,
                    title=title,
                    goal_text=goal_text,
                    frame_b64=frame_b64,
                    stalled_reason="",
                    reset_conv=reset_conv,
                    epoch_check=epoch_check,
                )
            except Exception as exc:
                self._log(f"[CoachAgent] 并行思考异常: {exc}")

        self._pool.submit(_job)
        return True

    def request_guidance_async(
        self,
        app_key: str,
        exe: str,
        title: str,
        goal_text: str,
        frame_b64: str,
        stalled_reason: str = "",
        cooldown_sec: float = 18.0,
    ) -> bool:
        """非阻塞触发后台思考指导（同一软件在冷却期内不重复触发，绝不拖慢 System 1）。"""
        now = time.monotonic()
        with self._lock:
            last_ts = self._inflight.get(app_key, 0.0)
            if not stalled_reason and (now - last_ts) < cooldown_sec:
                return False
            self._inflight[app_key] = now

        def _job() -> None:
            try:
                self.analyze_sync(
                    app_key=app_key,
                    exe=exe,
                    title=title,
                    goal_text=goal_text,
                    frame_b64=frame_b64,
                    stalled_reason=stalled_reason,
                )
            except Exception as exc:
                self._log(f"[CoachAgent] 后台思考异常: {exc}")

        self._pool.submit(_job)
        return True
