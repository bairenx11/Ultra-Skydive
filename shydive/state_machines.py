# -*- coding: utf-8 -*-
"""
双独立外挂状态机模块（与执行主机严格正交解耦）：
1) TaskStateFSM：纯任务状态与方向状态机
   - 只维护 {总目标, 模式(单次/任务持续), 当前阶段, 所处界面, 方向指令(CONTINUE/ROLLBACK/HOLD/FINISH)}；
   - 严禁输出具体操作规划或点击坐标，绝不干扰执行主机视觉决策。
2) PlaybookFSM：软件/网页使用说明与游戏深度攻略状态机
   - 监听前台软件/网页域名/游戏切换；
   - 通过百炼极速联网搜索 (enable_search=True, ~1.9s) 生成简易操作说明书或游戏运营意识卡，落盘缓存后 0ms 直读。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Optional

from openai import OpenAI

from .config import SkydiveConfig
from .os_context import is_foreground_game_process


# ---------------- 通用任务模式与前台应用识别 ----------------

_CONTINUOUS_TASK_HINTS = (
    "一直",
    "持续",
    "连续",
    "循环",
    "自动玩",
    "帮我玩",
    "再玩一局",
    "玩一局",
    "打一局",
    "代打",
    "挂机",
    "自主玩",
    "打完这局",
    "玩完这局",
    "盯着",
    "监控",
    "守着",
    "轮询",
    "把这些都",
    "全部整理",
    "搜集",
    "收集",
    "汇总",
    "刷完",
    "这一局",
    "玩这局",
)

_GAME_CONTEXT_NOUNS = (
    "云顶",
    "发条鸟",
    "霸天鸟",
    "试炼",
    "英雄联盟",
    "lol",
    "跳一跳",
    "自走棋",
    "对局",
    "备战",
    "棋盘",
)

_GAME_ACTIVE_PLAY_VERBS = (
    "玩",
    "打",
    "运营",
    "继续",
    "开始",
    "赢",
    "通关",
    "阵容",
    "追三",
)

_ONESHOT_NAV_VERBS = (
    "打开",
    "切到",
    "切换",
    "看看",
    "看一下",
    "查看",
    "关闭",
    "关掉",
    "退出",
    "最小化",
    "截图",
    "找到",
)

_CONTINUOUS_OVERRIDE_VERBS = (
    "玩",
    "打完",
    "打一局",
    "再玩",
    "自动",
    "代打",
    "挂机",
    "运营",
    "持续",
    "一直",
    "全程",
    "自主",
    "刷完",
    "监控",
    "守着",
    "全部整理",
    "汇总",
    "通关",
    "赢",
)

_TERMINAL_DONE_MARKERS = (
    "对局已结束",
    "本局结束",
    "对局结束",
    "游戏结束",
    "比赛结束",
    "已结算",
    "结算界面",
    "胜利结算",
    "失败结算",
    "第一名",
    "通关",
    "已通关",
    "挑战成功",
    "达成总目标",
    "退出游戏",
    "全部完成",
    "已全部完成",
    "全部整理完成",
    "没有更多",
    "无更多条目",
    "任务已全部结束",
)

_HOLD_SCREEN_MARKERS = (
    "战斗中",
    "战斗回合",
    "战斗进行",
    "战斗环节",
    "战斗倒计时",
    "战斗收尾",
    "战斗",
    "交战",
    "开战",
    "对战中",
    "对局加载",
    "对局已接受",
    "玩家加载",
    "结算动画",
    "加载中",
    "载入中",
    "匹配中",
    "倒计时",
    "过场",
    "过渡",
    "等待动画",
    "过场动画",
)

_GAME_KEYWORDS = (
    "云顶",
    "teamfight",
    "tft",
    "英雄联盟",
    "league of legends",
    "leagueclient",
    "valorant",
    "无畏契约",
    "原神",
    "genshin",
    "星穹铁道",
    "绝区零",
    "黑神话",
    "wukong",
    "dota",
    "cs2",
    "csgo",
    "pubg",
    "minecraft",
    "跳一跳",
    "炉石",
    "hearthstone",
    "金铲铲",
    "王者荣耀",
)

_BROWSER_EXES = (
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "360chrome.exe",
    "quark.exe",
)

_SKIP_SEARCH_EXES = (
    "explorer.exe",
    "searchhost.exe",
    "searchapp.exe",
    "searchui.exe",
    "shellexperiencehost.exe",
    "startmenuexperiencehost.exe",
    "lockapp.exe",
    "applicationframehost.exe",
    "cmd.exe",
    "powershell.exe",
    "windowsterminal.exe",
    "conhost.exe",
    "python.exe",
    "pythonw.exe",
    "notepad.exe",
    "calc.exe",
    "calculatorapp.exe",
    "mspaint.exe",
    "ace-helper.exe",
    "sguard64.exe",
    "sguardsvc64.exe",
    "wegame.exe",
    "browser.exe",
    "tgp_daemon.exe",
    "crossproxy.exe",
    "txplatform.exe",
    "side_web_view.exe",
)

_KNOWN_WEB_DOMAINS: list[tuple[str, str, str]] = [
    ("哔哩哔哩", "web_bilibili", "B站(哔哩哔哩网页版)"),
    ("bilibili", "web_bilibili", "B站(哔哩哔哩网页版)"),
    ("youtube", "web_youtube", "YouTube"),
    ("知乎", "web_zhihu", "知乎网页版"),
    ("小红书", "web_xiaohongshu", "小红书网页版"),
    ("抖音", "web_douyin", "抖音网页版"),
    ("网易云", "web_netease_music", "网易云音乐网页版"),
    ("淘宝", "web_taobao", "淘宝网页版"),
    ("京东", "web_jd", "京东网页版"),
    ("github", "web_github", "GitHub"),
    ("figma", "web_figma", "Figma网页版"),
    ("飞书", "web_feishu", "飞书文档/网页版"),
    ("notion", "web_notion", "Notion"),
    ("google", "web_google", "Google"),
    ("百度", "web_baidu", "百度"),
    ("deepseek", "web_deepseek", "DeepSeek网页端"),
    ("chatgpt", "web_chatgpt", "ChatGPT网页端"),
]


def detect_app_identity(exe: str, title: str, goal_text: str = "") -> tuple[str, str, str]:
    """
    识别当前前台上下文，返回 (app_key, kind, display_name):
    - kind: "game" | "web" | "app" | "system"
    """
    e = (exe or "").strip().lower()
    t = (title or "").strip()
    tl = t.lower()
    gl = (goal_text or "").lower()

    # 0. 过渡型/系统辅助窗口（搜索框、反作弊助手、WeGame 内嵌 WebView）一律跳过搜索
    if "side_web_view" in tl or "ace-helper" in tl or t == "搜索":
        return "system_transient", "system", (t[:16] or "系统窗口")

    # 1. 游戏识别（优先标题与进程，其次目标中的明确游戏名）
    if "云顶" in tl or "teamfight" in tl or "tft" in tl or "金铲铲" in tl:
        return "game_tft", "game", "云顶之弈"
    if "league of legends" in e or "leagueclient" in e or "英雄联盟" in tl:
        if "云顶" in gl or "tft" in gl or "弈" in gl or "棋子" in gl or "备战" in gl:
            return "game_tft", "game", "云顶之弈"
        return "game_lol", "game", "英雄联盟(LOL)"
    if is_foreground_game_process() or any(k in tl or k in e for k in _GAME_KEYWORDS):
        raw_name = re.sub(r"\.exe$", "", e) or t[:20] or "game"
        safe_key = "game_" + re.sub(r"[^a-z0-9_\u4e00-\u9fff]+", "_", raw_name.lower()).strip("_")[:24]
        return safe_key, "game", (t[:24] or raw_name)

    # 2. 浏览器网页按站点区分（避免整个 Chrome 混用一份说明）
    if e in _BROWSER_EXES:
        for kw, wkey, wname in _KNOWN_WEB_DOMAINS:
            if kw in tl:
                return wkey, "web", wname
        # 从浏览器标题提取站点名（通常形如 "页面标题 - 站点名 - Google Chrome"）
        clean_t = re.sub(r"\s*[-—|]\s*(Google Chrome|Microsoft Edge|Mozilla Firefox|Brave).*$", "", t, flags=re.I).strip()
        if clean_t:
            site_part = clean_t.split(" - ")[-1].strip()[:18]
            safe_key = "web_" + re.sub(r"[^a-z0-9_\u4e00-\u9fff]+", "_", site_part.lower()).strip("_")[:24]
            if safe_key != "web_":
                return safe_key, "web", f"{site_part}网页"
        return "system_browser_blank", "system", "浏览器空白页"

    # 3. 系统自带轻量窗口跳过联网搜索
    if not e or e in _SKIP_SEARCH_EXES:
        return f"system_{e or 'desktop'}", "system", (t[:20] or e or "桌面")

    # 4. 普通桌面软件
    base = re.sub(r"\.exe$", "", e)
    safe_key = "app_" + re.sub(r"[^a-z0-9_\u4e00-\u9fff]+", "_", base)[:28]
    disp = t.split(" - ")[-1].strip()[:20] if t else base
    return safe_key, "app", (disp or base)


def is_continuous_task(goal_text: str, fg_is_game: bool = False) -> bool:
    """判断是否为任务持续模式；明确区分“打开/切换看看/关闭”与真实持续游玩/批处理任务。"""
    t = (goal_text or "").strip().lower()
    if any(k in t for k in _ONESHOT_NAV_VERBS) and not any(k in t for k in _CONTINUOUS_OVERRIDE_VERBS):
        return False
    if any(k in t for k in _CONTINUOUS_TASK_HINTS):
        return True
    if (fg_is_game or any(n in t for n in _GAME_CONTEXT_NOUNS)) and any(
        v in t for v in _GAME_ACTIVE_PLAY_VERBS
    ):
        return True
    return False


# ---------------- 状态机 1：纯任务状态与方向机 (TaskStateFSM) ----------------

STATE_AUDIT_PROMPT = """你是桌面代理的独立状态审计机（TaskStateFSM）。
你只负责根据总目标、最新截图和历史状态，客观判断当前所处阶段与方向！
【绝对禁令】：严禁给出任何具体操作规划、步骤清单或点击坐标！绝不指挥鼠标怎么点！

严格只输出一行合法 JSON（禁止 Markdown 代码块）：
{"phase":"当前阶段<=12字","screen":"所处界面<=12字","directive":"CONTINUE|ROLLBACK|HOLD|FINISH","reason":"<=20字原因"}

方向指令判定标准：
- CONTINUE：界面正常且目标未完成，继续推进。
- ROLLBACK：误入了无关页面/遮挡弹窗/错误菜单，或连续卡死在无效界面，需要退回上一级或换路径。
- HOLD：处于游戏战斗回合/加载进度条/过场动画等无需抢点的等待窗口，本拍静默观察。
- FINISH：总目标已彻底达成（注意：任务持续模式下，除非整局游戏结算结束或全部批次做完，否则严禁输出 FINISH）。"""


def _normalize_stage_key(screen: str) -> str:
    """将主机上报的界面标签归一为稳定可操作主阶段键；战斗/加载/大厅/过场等过渡页返回空串，防无意义反复触发参谋。"""
    s = re.sub(r"\s+", "", (screen or "").strip())
    if not s:
        return ""
    if any(m in s for m in _HOLD_SCREEN_MARKERS):
        return ""
    if any(
        m in s
        for m in (
            "加载",
            "载入",
            "过渡",
            "过场",
            "倒计时",
            "对局已接受",
            "对局已找到",
            "大厅",
            "房间",
            "结算",
            "再玩一次",
            "开局",
            "桌面",
            "资源管理器",
            "文件资源管理器",
            "开始菜单",
            "任务栏",
            "切换窗口",
        )
    ):
        return ""
    for suf in ("棋盘", "商店", "界面", "页面", "期", "区", "窗口", "面板", "弹窗", "状态", "引导"):
        if len(s) > len(suf) + 1 and s.endswith(suf):
            s = s[: -len(suf)]
    return s[:16]


@dataclass(frozen=True)
class TaskStateSnapshot:
    """不可变只读快照：执行主机每拍 0ms 原子读取，零锁竞争。"""

    epoch: int = 0
    root_goal: str = ""
    task_mode: str = "oneshot"  # "oneshot" | "continuous_loop"
    phase: str = "空闲"
    screen: str = ""
    stage_key: str = ""
    stage_epoch: int = 0
    directive: str = "CONTINUE"  # "CONTINUE" | "ROLLBACK" | "HOLD" | "FINISH"
    reason: str = ""
    step_count: int = 0
    consecutive_no_change: int = 0
    rollback_count: int = 0
    recent_done: tuple[str, ...] = ()
    version: int = 0


class TaskStateFSM:
    """
    独立任务状态机：
    - 单写者维护当前任务的只读快照；
    - 常规步 0ms 本地确定性转移，异常/长周期节点可后台异步视觉审计校准，绝不阻塞主链路；
    - 严格不输出具体操作规划，杜绝与执行主机抢方向盘。
    """

    def __init__(
        self,
        config: SkydiveConfig,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._cfg = config
        self._on_log = on_log
        self._lock = threading.Lock()
        self._snap = TaskStateSnapshot()
        self._audit_inflight = False
        self._last_audit_mono = 0.0
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="task_fsm")
        self._client = OpenAI(
            api_key=self._cfg.api_key,
            base_url=self._cfg.dashscope_base_url,
            timeout=10.0,
        )

    def _log(self, msg: str) -> None:
        if self._on_log:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def begin_task(
        self,
        goal: str,
        epoch: Optional[int],
        screen: str = "",
        fg_is_game: bool = False,
    ) -> TaskStateSnapshot:
        """新任务启动：0ms 同步初始化状态机快照。"""
        ep = int(epoch or 0)
        continuous = is_continuous_task(goal, fg_is_game=fg_is_game)
        mode = "continuous_loop" if continuous else "oneshot"
        snap = TaskStateSnapshot(
            epoch=ep,
            root_goal=(goal or "").strip()[:80],
            task_mode=mode,
            phase=("持续任务_启动推进" if continuous else "单次任务_启动推进"),
            screen=(screen or "").strip()[:24],
            directive="CONTINUE",
            reason="新任务初始化",
            step_count=0,
            consecutive_no_change=0,
            rollback_count=0,
            version=1,
        )
        with self._lock:
            self._snap = snap
            self._audit_inflight = False
        self._log(f"[TaskFSM] init epoch={ep} mode={mode} goal={snap.root_goal!r}")
        return snap

    def reset(self) -> None:
        with self._lock:
            self._snap = TaskStateSnapshot()
            self._audit_inflight = False

    def get_snapshot(self) -> TaskStateSnapshot:
        with self._lock:
            return self._snap

    def on_host_feedback(
        self,
        step_idx: int,
        screen: str,
        action: str,
        screen_changed: bool,
        host_done: bool = False,
        host_why: str = "",
        loop_detected: str = "",
    ) -> TaskStateSnapshot:
        """主机每步执行落地后 0ms 回馈刷新状态机。"""
        scr_clean = (screen or "").strip()[:24]
        why_clean = (host_why or "").strip()[:40]

        with self._lock:
            cur = self._snap
            new_no_change = 0 if (screen_changed or action == "wait") else (cur.consecutive_no_change + 1)
            new_rollback = cur.rollback_count
            directive = cur.directive
            phase = cur.phase
            reason = why_clean or cur.reason

            # 1) 死循环 / 连续卡滞 -> 触发 ROLLBACK 方向信号
            if loop_detected:
                directive = "ROLLBACK"
                phase = "检测到循环_需回退换路"
                reason = f"{loop_detected}，需回退或切换路径"
                new_rollback += 1
            elif new_no_change >= 2 and not host_done:
                if cur.directive != "ROLLBACK":
                    directive = "ROLLBACK"
                    phase = "画面停滞_需回退或换入口"
                    reason = f"连续{new_no_change}步无变化"
                    new_rollback += 1
                else:
                    # 已经处于回退态但仍无变化，保留 ROLLBACK 计数供外层熔断判断
                    reason = f"回退后仍连续{new_no_change}步无变化"
            # 2) 主机上报 done 时的分流判定（单次模式 vs 任务持续模式）
            elif host_done:
                is_terminal = any(m in why_clean or m in scr_clean for m in _TERMINAL_DONE_MARKERS)
                if cur.task_mode == "continuous_loop" and not is_terminal:
                    # 任务持续模式：绝不因单小步完成而退出，自动进入下一拍持续推进或观战等待
                    if any(m in scr_clean or m in why_clean for m in _HOLD_SCREEN_MARKERS):
                        directive = "HOLD"
                        phase = "持续值守_等待窗口"
                        reason = why_clean or "当前处于等待/战斗窗口"
                    else:
                        directive = "CONTINUE"
                        phase = "持续任务_进入下一轮"
                        reason = f"子阶段完成({why_clean[:12]})，持续推进总目标"
                    new_no_change = 0
                else:
                    directive = "FINISH"
                    phase = "总目标已达成"
                    reason = why_clean or "已完成"
            # 3) 正常执行且界面发生变化
            else:
                if any(m in scr_clean for m in _HOLD_SCREEN_MARKERS) and cur.task_mode == "continuous_loop":
                    directive = "HOLD"
                    phase = "持续值守_等待窗口"
                    reason = f"界面处于{scr_clean}"
                elif cur.directive in ("ROLLBACK", "HOLD") and screen_changed:
                    directive = "CONTINUE"
                    phase = "已脱困_恢复推进" if cur.directive == "ROLLBACK" else "窗口就绪_继续推进"
                    reason = f"界面已切换至{scr_clean or '新状态'}"
                else:
                    directive = "CONTINUE"
                    phase = "持续推进中" if cur.task_mode == "continuous_loop" else "执行推进中"
                    reason = f"第{step_idx}步({action})已完成"

            recent_done = cur.recent_done
            if action not in ("wait", "verify_done", "continue_loop"):
                entry_txt = f"#{step_idx} {action}({why_clean[:12] or scr_clean[:8]})"
                recent_done = (recent_done + (entry_txt,))[-5:]

            new_stage_key = cur.stage_key
            new_stage_epoch = cur.stage_epoch
            norm_sk = _normalize_stage_key(scr_clean or cur.screen)
            if directive not in ("HOLD", "FINISH") and norm_sk:
                entered_from_hold = cur.directive == "HOLD" and directive == "CONTINUE"
                switched_stage = norm_sk != cur.stage_key
                if entered_from_hold or switched_stage:
                    new_stage_key = norm_sk
                    new_stage_epoch = cur.stage_epoch + 1

            updated = replace(
                cur,
                screen=scr_clean or cur.screen,
                stage_key=new_stage_key,
                stage_epoch=new_stage_epoch,
                directive=directive,
                phase=phase,
                reason=reason[:40],
                step_count=int(step_idx),
                consecutive_no_change=new_no_change,
                rollback_count=new_rollback,
                recent_done=recent_done,
                version=cur.version + 1,
            )
            self._snap = updated

        if updated.directive != cur.directive or updated.phase != cur.phase or updated.stage_epoch != cur.stage_epoch:
            self._log(
                f"[TaskFSM] v{updated.version} dir={updated.directive} phase={updated.phase!r} "
                f"scr={updated.screen!r} stage_ep={updated.stage_epoch}({updated.stage_key}) ({updated.reason})"
            )
        return updated

    def request_visual_audit_async(
        self,
        frame_b64: str,
        epoch: Optional[int],
        cooldown_sec: float = 5.0,
    ) -> None:
        """后台异步纯状态审计：不阻塞主机，仅更新 phase/screen/directive（绝不给操作规划）。"""
        now = time.monotonic()
        with self._lock:
            snap = self._snap
            if self._audit_inflight or (now - self._last_audit_mono) < cooldown_sec:
                return
            if not snap.root_goal or snap.directive == "FINISH":
                return
            if epoch is not None and snap.epoch != int(epoch):
                return
            self._audit_inflight = True
            self._last_audit_mono = now
            target_epoch = snap.epoch
            target_ver = snap.version

        def _worker() -> None:
            try:
                user_msg = (
                    f"总目标：{snap.root_goal}\n"
                    f"运行模式：{'任务持续模式(除非终局/全部完成否则禁止FINISH)' if snap.task_mode == 'continuous_loop' else '单次任务模式'}\n"
                    f"上一步状态：phase={snap.phase} | screen={snap.screen} | directive={snap.directive} | 无变化步数={snap.consecutive_no_change}\n"
                    "请看最新截图，只输出当前状态与方向 JSON（禁止任何操作步骤或坐标）。"
                )
                resp = self._client.chat.completions.create(
                    model=self._cfg.planner_model,
                    messages=[
                        {"role": "system", "content": STATE_AUDIT_PROMPT},
                        {
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{frame_b64}"}},
                                {"type": "text", "text": user_msg},
                            ],
                        },
                    ],
                    temperature=0.0,
                    max_tokens=110,
                    extra_body={"enable_thinking": False},
                )
                raw = (resp.choices[0].message.content or "").strip()
                s, e = raw.find("{"), raw.rfind("}")
                if s >= 0 and e > s:
                    obj = json.loads(raw[s : e + 1])
                    d = str(obj.get("directive") or "").strip().upper()
                    if d not in ("CONTINUE", "ROLLBACK", "HOLD", "FINISH"):
                        return
                    with self._lock:
                        cur = self._snap
                        # 仅当仍处于同一任务 epoch 且未进入终局时原子合并
                        if cur.epoch != target_epoch or cur.directive == "FINISH":
                            return
                        if cur.task_mode == "continuous_loop" and d == "FINISH":
                            why_a = str(obj.get("reason") or "")
                            if not any(m in why_a for m in _TERMINAL_DONE_MARKERS):
                                d = "CONTINUE"
                        self._snap = replace(
                            cur,
                            phase=str(obj.get("phase") or cur.phase)[:18],
                            screen=str(obj.get("screen") or cur.screen)[:24],
                            directive=d,
                            reason=f"[审计]{str(obj.get('reason') or '')[:26]}",
                            version=cur.version + 1,
                        )
                        self._log(
                            f"[TaskFSM:Audit] v{self._snap.version} (from v{target_ver}) "
                            f"dir={self._snap.directive} phase={self._snap.phase!r} {self._snap.reason}"
                        )
            except Exception as exc:
                self._log(f"[TaskFSM:Audit] 异步审计忽略: {exc}")
            finally:
                with self._lock:
                    self._audit_inflight = False

        self._pool.submit(_worker)

    def format_for_host(self) -> str:
        """生成纯客观记录台账（仅作事实与状态共享给主机/参谋/后勤，绝不输出具体操作规划或决策）。"""
        s = self.get_snapshot()
        if not s.root_goal:
            return ""
        mode_lbl = (
            "任务持续模式(子步完成不要退出，持续推进直到终局或用户喊停)"
            if s.task_mode == "continuous_loop"
            else "单次任务"
        )
        dir_hint = {
            "CONTINUE": "CONTINUE(正常推进)",
            "ROLLBACK": "ROLLBACK(连续停滞或走偏，建议回退/换路径)",
            "HOLD": "HOLD(当前处于等待窗口)",
            "FINISH": "FINISH(总目标已达成)",
        }.get(s.directive, s.directive)
        done_str = " -> ".join(s.recent_done) if s.recent_done else "暂无"
        return (
            f"【状态机·客观记录台账(仅作记录，不作决策)】：总目标={s.root_goal} | 模式={mode_lbl} | "
            f"当前状态={s.phase} | 所处界面={s.screen or '待确认'} | 方向={dir_hint}"
            + (f" ({s.reason})" if s.reason else "")
            + f" | 近期已执行={done_str}"
        )

    def format_ledger(self) -> str:
        """format_for_host 的语义别名，供参谋与后勤模型读取。"""
        return self.format_for_host()


# ---------------- 状态机 2：联网软件说明与游戏攻略机 (PlaybookFSM) ----------------

_APP_GUIDE_SEARCH_PROMPT = """你是桌面软件/网页速查攻略生成器。
请联网检索该软件或网站最新版本的真实桌面界面布局、高频入口、隐藏菜单和核心快捷键，提炼为不超过 130 字的单段极简操作速查提示（不要客套、不要 Markdown 标题、不要编造具体像素坐标）。"""

_GAME_GUIDE_SEARCH_PROMPT = """你是 PC 游戏顶级实战意识攻略生成器。
请联网检索该游戏当前版本的界面交互规则、动态阶段允许与禁止的操作技巧（例如切换状态/使用道具/合成与拖拽规则）、核心快捷键以及宏观运营与推进策略，提炼为不超过 220 字的高密度实战提示词（不要废话、不要 Markdown 标题、不要编造像素坐标）。"""

# 通用桌面架构：不再硬编码任何单一游戏的特化规则，一切软件/游戏专属操作技巧均由军师与联网攻略动态生成
_BUILTIN_FALLBACK_PLAYBOOKS: dict[str, dict[str, Any]] = {}


class PlaybookFSM:
    """
    独立软件/网页说明书 & 游戏深度攻略状态机：
    - 仅在任务启动或前台软件/网页切换时触发；
    - 优先 0ms 读取内存/本地持久化缓存 (memory/playbooks.json)；
    - 缓存未命中时通过百炼 enable_search=True (~1.9s) 极速联网生成简易提示词并落盘；
    - 游戏首次无联网缓存时可短暂同步等待拿到最新攻略，普通软件后台异步预热零阻塞。
    """

    CACHE_TTL_SEC = 7 * 24 * 3600  # 缓存 7 天自动刷新

    def __init__(
        self,
        config: SkydiveConfig,
        memory_path: Optional[Path] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._cfg = config
        self._on_log = on_log
        self._lock = threading.Lock()
        self._memory_path = memory_path or (Path(__file__).resolve().parent / "memory" / "playbooks.json")
        self._cache: dict[str, dict[str, Any]] = {}
        self._inflight: set[str] = set()
        self._on_demand_topic: str = ""
        self._on_demand_note: str = ""
        self._on_demand_app: str = ""
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="playbook_fsm")
        self._client = OpenAI(
            api_key=self._cfg.api_key,
            base_url=self._cfg.dashscope_base_url,
            timeout=8.0,
            max_retries=0,
        )
        self._load_disk_cache()

    def _log(self, msg: str) -> None:
        if self._on_log:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def _load_disk_cache(self) -> None:
        try:
            if self._memory_path.exists():
                data = json.loads(self._memory_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._cache = data
        except Exception as exc:
            self._log(f"[PlaybookFSM] 读取本地攻略缓存失败: {exc}")

    def _save_disk_cache(self) -> None:
        try:
            self._memory_path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                snapshot = dict(self._cache)
            self._memory_path.write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            self._log(f"[PlaybookFSM] 写入本地攻略缓存失败: {exc}")

    def _is_fresh_entry(self, entry: Optional[dict[str, Any]]) -> bool:
        if not entry or not entry.get("guide"):
            return False
        if entry.get("builtin"):
            return False
        ts = float(entry.get("updated_ts") or 0.0)
        return (time.time() - ts) < self.CACHE_TTL_SEC

    def _fetch_playbook_sync(self, app_key: str, kind: str, display_name: str, goal_text: str) -> Optional[str]:
        t0 = time.perf_counter()
        sys_prompt = _GAME_GUIDE_SEARCH_PROMPT if kind == "game" else _APP_GUIDE_SEARCH_PROMPT
        user_q = (
            f"目标软件/网站/游戏：{display_name}（标识={app_key}，类别={kind}）\n"
            f"用户当前任务意图：{(goal_text or '常规操作')[:60]}\n"
            "请联网核实最新版本操作方式/攻略，直接输出单段紧凑提示词。"
        )
        try:
            resp = self._client.chat.completions.create(
                model=self._cfg.planner_model,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_q},
                ],
                temperature=0.1,
                max_tokens=(260 if kind == "game" else 180),
                extra_body={"enable_thinking": False, "enable_search": True},
            )
            guide = (resp.choices[0].message.content or "").strip()
            guide = re.sub(r"\s+", " ", guide)[: (240 if kind == "game" else 150)]
            dt = time.perf_counter() - t0
            if guide:
                with self._lock:
                    self._cache[app_key] = {
                        "app_key": app_key,
                        "kind": kind,
                        "app_name": display_name,
                        "guide": guide,
                        "updated_ts": time.time(),
                        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                self._save_disk_cache()
                self._log(f"[PlaybookFSM] 联网更新攻略 OK: {display_name}({kind}) dt={dt:.2f}s len={len(guide)}")
                return guide
        except Exception as exc:
            self._log(f"[PlaybookFSM] 联网检索失败({display_name}): {exc}")
        finally:
            with self._lock:
                self._inflight.discard(app_key)
        return None

    def request_info_async(
        self,
        topic: str,
        exe: str = "",
        title: str = "",
        goal_text: str = "",
    ) -> None:
        """主机按需点单异步检索：绝不阻塞主机当前步，查回结果自动挂载供下一拍 0ms 读取。"""
        clean_topic = re.sub(r"\s+", " ", (topic or "").strip())[:40]
        if not clean_topic:
            return
        app_key, kind, disp = detect_app_identity(exe, title, goal_text)
        req_key = f"need::{app_key}::{clean_topic}"
        with self._lock:
            if req_key in self._inflight:
                return
            if self._on_demand_topic == clean_topic and self._on_demand_note:
                return
            self._inflight.add(req_key)

        def _worker() -> None:
            t0 = time.perf_counter()
            msgs = [
                {
                    "role": "system",
                    "content": "你是桌面代理后台资料检索助手。请快速给出关键快捷键/入口位置/玩法规则，提炼为不超过130字的单段紧凑中文提示，绝不编造像素坐标。",
                },
                {
                    "role": "user",
                    "content": f"当前应用/界面：{disp}（{app_key}）\n主机需要了解：{clean_topic}\n任务背景：{(goal_text or '')[:60]}",
                },
            ]
            note = ""
            try:
                try:
                    resp = self._client.chat.completions.create(
                        model=self._cfg.planner_model,
                        messages=msgs,
                        temperature=0.1,
                        max_tokens=160,
                        timeout=6.5,
                        extra_body={"enable_thinking": False, "enable_search": True},
                    )
                except Exception:
                    # 联网搜过慢或超时，立刻降级为模型原生常识速查（绝不让主机白等）
                    resp = self._client.chat.completions.create(
                        model=self._cfg.planner_model,
                        messages=msgs,
                        temperature=0.1,
                        max_tokens=160,
                        timeout=10.0,
                        extra_body={"enable_thinking": False},
                    )
                note = re.sub(r"\s+", " ", (resp.choices[0].message.content or "").strip())[:160]
                if note:
                    with self._lock:
                        self._on_demand_topic = clean_topic
                        self._on_demand_note = note
                        self._on_demand_app = app_key
                    self._log(
                        f"[PlaybookFSM:Need] 后台查回({clean_topic}) dt={time.perf_counter()-t0:.2f}s -> 下拍可用"
                    )
            except Exception as exc:
                self._log(f"[PlaybookFSM:Need] 点单检索忽略({clean_topic}): {exc}")
            finally:
                with self._lock:
                    self._inflight.discard(req_key)

        self._pool.submit(_worker)

    def ensure_playbook(
        self,
        exe: str,
        title: str,
        goal_text: str = "",
        allow_search: bool = True,
        block_if_game_missing: bool = False,
        wait_timeout_sec: float = 0.0,
    ) -> tuple[str, str]:
        """
        检查并返回当前前台软件/网页/游戏的最新攻略卡 (app_key, formatted_line)：
        - 严格 0ms 非阻塞：有资料就立刻带上，没有就由主机先凭视觉/UIA直接执行；
        - 仅首次进入真实游戏(kind=='game')且无联网缓存时后台异步顺手预热一次，不再对普通过渡软件盲搜。
        """
        app_key, kind, disp = detect_app_identity(exe, title, goal_text)
        if kind == "system":
            return app_key, ""

        need_search = False
        if kind == "game" and allow_search:
            with self._lock:
                entry = self._cache.get(app_key)
                if not self._is_fresh_entry(entry) and app_key not in self._inflight:
                    self._inflight.add(app_key)
                    need_search = True

        if need_search:
            self._pool.submit(self._fetch_playbook_sync, app_key, kind, disp, goal_text)

        return app_key, self.format_for_host(app_key, disp_override=disp, kind_override=kind)

    def format_for_host(
        self,
        app_key: str,
        disp_override: str = "",
        kind_override: str = "",
    ) -> str:
        """0ms 只读当前 app_key 的物理操作铁律 + 联网补充 + 主机按需点单资料。"""
        with self._lock:
            entry = self._cache.get(app_key)
            od_topic = self._on_demand_topic
            od_note = self._on_demand_note
            od_app = self._on_demand_app
        builtin = _BUILTIN_FALLBACK_PLAYBOOKS.get(app_key)

        guide_parts: list[str] = []
        if builtin and builtin.get("guide"):
            guide_parts.append(str(builtin["guide"]))
        if entry and entry.get("guide"):
            web_txt = str(entry["guide"])[:160]
            if guide_parts:
                guide_parts.append(f"联网攻略补充: {web_txt}")
            else:
                guide_parts.append(web_txt)

        if od_note and (not od_app or od_app == app_key or app_key.startswith("system_")):
            guide_parts.append(f"按需资料({od_topic}): {od_note}")

        if not guide_parts:
            return ""
        meta = entry or builtin or {}
        kind = meta.get("kind") or kind_override or "app"
        name = meta.get("app_name") or disp_override or app_key
        tag = "游戏攻略与意识卡" if kind == "game" else "软件/网页速查说明"
        return f"【状态机2·{tag}({name})】：{' | '.join(guide_parts)}"


# ---------------- 1) 后台联网+思考后勤模型 (LogisticsAdvisor: qwen4-max, enable_search + thinking_budget) ----------------


def _downscale_b64_jpeg(frame_b64: str, max_width: int = 1024, quality: int = 80) -> str:
    """将高清截图安全缩放至 <=max_width，降低后台后勤大模型上传与推理耗时；失败则原样返回。"""
    if not frame_b64:
        return frame_b64
    try:
        import base64
        import io
        from PIL import Image

        raw = base64.b64decode(frame_b64)
        with Image.open(io.BytesIO(raw)) as im:
            if im.width <= max_width:
                return frame_b64
            new_h = max(1, int(round(im.height * (max_width / float(im.width)))))
            resized = im.convert("RGB").resize((max_width, new_h), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            resized.save(buf, format="JPEG", quality=quality)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return frame_b64


LOGISTICS_ADVISOR_PROMPT = """你是 Skydive 桌面双脑系统的后台【联网+思考】软件资料官（qwen4-max）。
【双脑协同架构】：
- 你的唯一搭档是直看 1920 高清画面的前线【操作主机】（deepseek-v4.1-flash-1214）；它直觉定位与微操极强，但需要一份**精准、可跨任务长期复用**的当前软件版本交互手册。
- 随请求附带的截图**仅用于识别“当前准确软件/游戏名称、版本代际与真实UI区块分布”**！
- **严禁污染铁律**：严禁将任何单次具体任务（如某首具体歌名、具体搜索词、某条弹幕或临时文件名）写进手册！必须产出通用、干净、可覆盖该软件各类操作的权威指南（严禁编造像素坐标，严禁客套废话）。

【输出格式（总字数 350~550 字，直奔主题）】：
1. 【软件版本与真实UI分区】：先点明识别出的软件/游戏名称与版本代际，准确描述当前版本各核心控件所在的大致面板方位（左栏/顶栏/底栏左侧/底栏右侧/弹窗等，必须严格以截图真实布局为准，严禁套用旧版印象）。
2. 【核心交互手法与快捷键】：列出该软件完成常见操作必备的地道交互（如悬停显隐按钮、滚轮/拖动微调、右击菜单、拖拽规则、核心全局快捷键，以及点击失效时的替代操作）。
3. 【阶段操作闭环与通用红线】：点明该软件/游戏在每个可操作阶段的标准执行顺序（如先清理前置阻塞项、收集或核对场上可用资源 → 再做核心编辑/购买/配置 → 最后才点提交/推进/开战等不可逆按钮），以及切换已开窗口优先等通用避坑红线。
最后单独一行输出（用于语音识别热词增强）：
【领域热词】：词1、词2、词3、词4"""

ROUND_STRATEGIST_PROMPT = LOGISTICS_ADVISOR_PROMPT


@dataclass(frozen=True)
class RoundPlanSnapshot:
    round_tag: str = ""
    guide_text: str = ""
    topic_notes: tuple[tuple[str, str], ...] = ()
    created_step: int = 0
    version: int = 0
    updated_at: str = ""


class LogisticsAdvisor:
    """
    后台联网+思考后勤模型（qwen4-max, enable_search=True, thinking_budget=350）：
    - 支持全量总览（topic=""）与前线主机按板块主动点查（topic="指定板块"）；
    - 使用 <=1024w 缩图防止超时，并带关思考联网兜底，确保稳出高可用参考资料。
    """

    def __init__(
        self,
        config: SkydiveConfig,
        on_log: Optional[Callable[[str], None]] = None,
        on_context_update: Optional[Callable[[str, str], None]] = None,
        on_debug_update: Optional[Callable[[str, dict[str, Any]], None]] = None,
    ) -> None:
        self._cfg = config
        self._on_log = on_log
        self._on_context_update = on_context_update
        self._on_debug_update = on_debug_update
        self._lock = threading.Lock()
        self._plan: Optional[RoundPlanSnapshot] = None
        self._by_app: dict[str, RoundPlanSnapshot] = {}
        self._active_app_key: str = ""
        self._last_done_mono: float = 0.0
        self._inflight: bool = False
        self._version: int = 0
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="logistics_async")
        self._client = OpenAI(
            api_key=self._cfg.api_key,
            base_url=self._cfg.dashscope_base_url,
            timeout=32.0,
            max_retries=0,
        )

    def set_context_callback(self, cb: Optional[Callable[[str, str], None]]) -> None:
        """注册后勤语境同步回调 (app_label, domain_snippet)，用于实时更新语音识别领域语境。"""
        self._on_context_update = cb

    def set_debug_callback(self, cb: Optional[Callable[[str, dict[str, Any]], None]]) -> None:
        """注册三脑实时调试回调 (role='logistics', payload)。"""
        self._on_debug_update = cb

    def _emit_debug(self, payload: dict[str, Any]) -> None:
        if self._on_debug_update is not None:
            try:
                self._on_debug_update("logistics", payload)
            except Exception:
                pass

    def _log(self, msg: str) -> None:
        if self._on_log:
            try:
                self._on_log(msg)
            except Exception:
                pass

    def clear(self) -> None:
        """仅重置当前活跃指针，保留按 app_key 归档的软件后勤手册供秒切复用。"""
        with self._lock:
            self._plan = None
            self._active_app_key = ""
            self._last_done_mono = 0.0

    def clear_all(self) -> None:
        with self._lock:
            self._plan = None
            self._by_app.clear()
            self._active_app_key = ""
            self._last_done_mono = 0.0

    def has_app_plan(self, app_key: str) -> bool:
        ak = (app_key or "").strip()
        if not ak:
            return False
        with self._lock:
            snap = self._by_app.get(ak)
            return bool(snap and (snap.guide_text or snap.topic_notes))

    def activate_app(self, app_key: str) -> bool:
        """0ms 切换至已缓存的同软件后勤手册，绝不同软件内重复重查。"""
        ak = (app_key or "").strip()
        if not ak or ak.startswith("system_"):
            return False
        with self._lock:
            snap = self._by_app.get(ak)
            if snap is None or (not snap.guide_text and not snap.topic_notes):
                return False
            already = self._active_app_key == ak and self._plan is snap
            self._plan = snap
            self._active_app_key = ak
        if not already:
            self._log(f"[Logistics:Cache] 0ms命中复用 {ak} 后勤手册 v{snap.version}")
            self._emit_debug(
                {
                    "status": f"缓存命中({ak})",
                    "model": self._cfg.strategist_model,
                    "version": snap.version,
                    "dt": 0.0,
                    "step": snap.created_step,
                    "updated_at": snap.updated_at,
                    "text": self.format_compact_for_host(max_chars=1200),
                }
            )
        return True

    def get_snapshot(self) -> Optional[RoundPlanSnapshot]:
        with self._lock:
            return self._plan

    def has_active_plan(self) -> bool:
        with self._lock:
            return bool(self._plan and (self._plan.guide_text or self._plan.topic_notes))

    def wait_idle(self, timeout: float = 40.0) -> None:
        """等待当前后台后勤推理结束（主要用于单元测试验证）。"""
        deadline = time.monotonic() + max(0.1, float(timeout))
        while time.monotonic() < deadline:
            with self._lock:
                if not self._inflight:
                    return
            time.sleep(0.05)

    def request_strategy_async(
        self,
        frame_b64: str,
        root_goal: str,
        playbook_text: str = "",
        user_feedback: str = "",
        recent_trace: str = "",
        app_label: str = "",
        step_idx: int = 1,
        min_interval_sec: float = 60.0,
        force: bool = False,
        topic: str = "",
        app_key: str = "",
    ) -> bool:
        """0ms 后台异步触发后勤联网+思考分析；严格拒绝桌面/system_*污染，仅基于软件版本与界面布局生成可复用手册。"""
        now = time.monotonic()
        clean_topic = re.sub(r"\s+", " ", (topic or "").strip())[:32]
        eff_app_key = (app_key or "").strip()
        if not eff_app_key or eff_app_key.startswith("system_"):
            return False
        with self._lock:
            if self._inflight:
                return False
            if not force and not clean_topic and self._plan is not None and (now - self._last_done_mono) < float(min_interval_sec):
                return False
            self._inflight = True

        parts = []
        if app_label:
            parts.append(f"【目标软件/窗口标识】：{app_label}（app_key={eff_app_key}）")
        if playbook_text:
            parts.append(f"【已有本地攻略线索】：{playbook_text[:350]}")
        if clean_topic:
            if recent_trace:
                parts.append(f"【前线受阻情况】：{recent_trace[:260]}")
            parts.append(
                f"【主机主动点查指定板块】：{clean_topic}\n"
                "请结合联网检索与深度思考，**仅针对该软件的这一板块**输出 200~320 字硬核操作技巧（快捷键/精确交互方式/机制边界/失效排查要点），不要包含单次具体搜索词或曲目名，严禁编造像素坐标，最后附一行 `【领域热词】：词1、词2、词3、词4`。"
            )
        else:
            parts.append(
                "请仅用截图识别当前【准确软件名称、版本代际与真实UI区块分布】，并结合联网检索与深度思考，输出一份**不包含任何单次具体歌名/文件名/搜索词、可长期跨任务复用的纯净软件手册**（350~550字，包含【软件版本与真实UI分区】【核心交互手法与快捷键】【宏观大方向与通用红线】+ 末尾单行【领域热词】）。"
            )
        user_prompt = "\n".join(parts)
        compact_b64 = _downscale_b64_jpeg(frame_b64, max_width=896, quality=78)

        def _worker() -> None:
            t0 = time.perf_counter()
            mode_lbl = f"板块:{clean_topic}" if clean_topic else "联网+思考"
            self._emit_debug(
                {
                    "status": f"检索思考中({mode_lbl})...",
                    "model": self._cfg.strategist_model,
                    "step": step_idx,
                    "updated_at": time.strftime("%H:%M:%S"),
                }
            )
            req_msgs = [
                {"role": "system", "content": LOGISTICS_ADVISOR_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{compact_b64}"}},
                        {"type": "text", "text": user_prompt},
                    ],
                },
            ]
            raw = ""
            used_fallback = False
            try:
                try:
                    lg_kwargs: dict[str, Any] = {
                        "model": self._cfg.strategist_model,
                        "messages": req_msgs,
                        "max_tokens": (700 if clean_topic else 1000),
                        "temperature": 0.2,
                        "timeout": 26.0,
                        "extra_body": {
                            "enable_search": True,
                            "enable_thinking": True,
                            "thinking_budget": 350,
                        },
                    }
                    if "deepseek" in self._cfg.strategist_model.lower():
                        lg_kwargs["reasoning_effort"] = "low"
                        lg_kwargs["max_tokens"] = 1800
                        lg_kwargs["extra_body"] = {"enable_search": True, "enable_thinking": True}
                    resp = self._client.chat.completions.create(**lg_kwargs)
                    msg = resp.choices[0].message if resp.choices else None
                    raw = (msg.content or "").strip() if msg else ""
                except Exception as exc_tk:
                    self._log(f"[Logistics:Async] 联网+思考首轮异常({exc_tk}) -> 联网直出兜底重试")
                    raw = ""

                if not raw:
                    used_fallback = True
                    resp_fb = self._client.chat.completions.create(
                        model=self._cfg.strategist_model,
                        messages=req_msgs,
                        max_tokens=650,
                        temperature=0.2,
                        timeout=18.0,
                        extra_body={"enable_search": True, "enable_thinking": False},
                    )
                    msg_fb = resp_fb.choices[0].message if resp_fb.choices else None
                    raw = (msg_fb.content or "").strip() if msg_fb else ""

                dt = time.perf_counter() - t0
                hw_match = re.search(r"【领域热词】[：:]\s*([^\n]+)", raw)
                hw_line = hw_match.group(1).strip()[:80] if hw_match else ""
                cleaned_raw = re.sub(r"\n?【领域热词】[：:][^\n]*", "", raw).strip()
                guide = re.sub(r"\n{3,}", "\n\n", cleaned_raw)[: (520 if clean_topic else 1300)]
                if guide:
                    with self._lock:
                        self._version += 1
                        prev_guide = self._plan.guide_text if self._plan is not None else ""
                        prev_topics = list(self._plan.topic_notes) if self._plan is not None else []
                        if clean_topic:
                            prev_topics = [(t, c) for (t, c) in prev_topics if t != clean_topic]
                            prev_topics.append((clean_topic, guide))
                            prev_topics = prev_topics[-4:]
                            new_guide = prev_guide
                        else:
                            new_guide = guide
                        snap = RoundPlanSnapshot(
                            round_tag=f"step#{step_idx}" + (f":{clean_topic}" if clean_topic else ""),
                            guide_text=new_guide,
                            topic_notes=tuple(prev_topics),
                            created_step=int(step_idx),
                            version=self._version,
                            updated_at=time.strftime("%H:%M:%S"),
                        )
                        self._plan = snap
                        if eff_app_key and not eff_app_key.startswith("system_"):
                            self._by_app[eff_app_key] = snap
                            self._active_app_key = eff_app_key
                        self._last_done_mono = time.monotonic()
                    if hw_line and self._on_context_update is not None:
                        try:
                            self._on_context_update(app_label or eff_app_key, "热词：" + hw_line)
                        except Exception:
                            pass
                    self._log(
                        f"[Logistics:Async] {self._cfg.strategist_model}({mode_lbl}{'|兜底' if used_fallback else ''}) "
                        f"dt={dt:.2f}s v{snap.version} len={len(guide)} -> 后勤资料已更新"
                    )
                    self._emit_debug(
                        {
                            "status": f"已就绪({mode_lbl})",
                            "model": self._cfg.strategist_model,
                            "version": snap.version,
                            "dt": round(dt, 2),
                            "step": step_idx,
                            "updated_at": snap.updated_at,
                            "text": self.format_compact_for_host(max_chars=1200),
                        }
                    )
                else:
                    self._log(f"[Logistics:Async] 返回为空 (dt={dt:.2f}s)")
                    self._emit_debug(
                        {
                            "status": "返回为空",
                            "model": self._cfg.strategist_model,
                            "dt": round(dt, 2),
                            "updated_at": time.strftime("%H:%M:%S"),
                        }
                    )
            except Exception as exc:
                self._log(f"[Logistics:Async] 后台分析忽略 ({time.perf_counter()-t0:.2f}s): {exc}")
                self._emit_debug(
                    {
                        "status": f"异常({str(exc)[:32]})",
                        "model": self._cfg.strategist_model,
                        "dt": round(time.perf_counter() - t0, 2),
                        "updated_at": time.strftime("%H:%M:%S"),
                    }
                )
            finally:
                with self._lock:
                    self._inflight = False

        self._pool.submit(_worker)
        return True

    def format_for_host(self) -> str:
        """0ms 只读最新完整后勤资料（含点查板块卡）。"""
        s = self.get_snapshot()
        if s is None or (not s.guide_text and not s.topic_notes):
            return ""
        blocks: list[str] = []
        if s.guide_text:
            blocks.append(s.guide_text)
        for topic_name, topic_body in s.topic_notes:
            blocks.append(f"【专项板块·{topic_name}】：{topic_body}")
        return (
            f"【后勤资料库(联网+思考 · {self._cfg.strategist_model} v{s.version} @ {s.updated_at})】：\n"
            + "\n".join(blocks)
        )

    def format_compact_for_host(self, max_chars: int = 1200) -> str:
        """提取<=max_chars字去重紧凑核心规则卡，优先保留最新点查板块卡与关键技巧。"""
        s = self.get_snapshot()
        if s is None or (not s.guide_text and not s.topic_notes):
            return ""
        lines: list[str] = []
        seen: set[str] = set()
        # 优先放最新按需点查的板块卡，确保不被总览截断挤掉
        for topic_name, topic_body in reversed(s.topic_notes):
            clean_tb = re.sub(r"\s+", " ", topic_body).strip()
            if clean_tb:
                entry = f"[专项·{topic_name}] {clean_tb}"
                if entry not in seen:
                    seen.add(entry)
                    lines.append(entry)
        for raw_ln in (s.guide_text or "").splitlines():
            ln = re.sub(r"\s+", " ", raw_ln).strip()
            if not ln:
                continue
            if re.match(r"^(以下是针对|好的，|下面为你|针对当前)", ln):
                continue
            if ln not in seen:
                seen.add(ln)
                lines.append(ln)
        compact = " | ".join(lines) if lines else re.sub(r"\s+", " ", s.guide_text).strip()
        if len(compact) > max_chars:
            compact = compact[: max_chars - 3].rstrip() + "..."
        return f"【后勤精炼卡(v{s.version})】：{compact}"


RoundStrategist = LogisticsAdvisor
