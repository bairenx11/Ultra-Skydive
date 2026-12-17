# -*- coding: utf-8 -*-
"""Win32 <1ms 系统感知模块：获取当前前台窗口、进程名与鼠标实时物理/归一化坐标。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Optional

from .screen_capture import MonitorRect

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def get_foreground_window_info() -> dict[str, Any]:
    """零依赖获取当前前台窗口句柄、标题与进程 exe 名（异常时安全降级）。"""
    info: dict[str, Any] = {"hwnd": 0, "pid": 0, "exe": "", "title": ""}
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return info
        info["hwnd"] = hwnd

        length = int(user32.GetWindowTextLengthW(hwnd) or 0)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            info["title"] = (buf.value or "").strip()

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        info["pid"] = int(pid.value)
        if pid.value:
            hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if hproc:
                try:
                    size = wintypes.DWORD(512)
                    exe_buf = ctypes.create_unicode_buffer(512)
                    if kernel32.QueryFullProcessImageNameW(hproc, 0, exe_buf, ctypes.byref(size)):
                        full_path = (exe_buf.value or "").strip()
                        if full_path:
                            info["exe"] = Path(full_path).name
                finally:
                    kernel32.CloseHandle(hproc)
    except Exception:
        pass
    return info


def get_cursor_info(monitor: Optional[MonitorRect] = None) -> dict[str, Any]:
    """获取当前鼠标物理像素坐标与 0..1000 归一化坐标。"""
    px, py = 0, 0
    try:
        pt = _POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            px, py = int(pt.x), int(pt.y)
    except Exception:
        pass

    if monitor is not None:
        left, top = int(monitor.left), int(monitor.top)
        width = max(1, int(monitor.width))
        height = max(1, int(monitor.height))
    else:
        left, top = 0, 0
        try:
            width = max(1, int(ctypes.windll.user32.GetSystemMetrics(0) or 1920))
            height = max(1, int(ctypes.windll.user32.GetSystemMetrics(1) or 1080))
        except Exception:
            width, height = 1920, 1080

    nx = int(round(max(0.0, min(1000.0, ((px - left) / max(1, width - 1)) * 1000.0))))
    ny = int(round(max(0.0, min(1000.0, ((py - top) / max(1, height - 1)) * 1000.0))))
    return {"px": [px, py], "norm": [nx, ny]}


_GAME_EXE_HINTS = (
    "league of legends",
    "leagueclient",
    "valorant",
    "cs2",
    "csgo",
    "dota2",
    "genshin",
    "yuanshen",
    "narakabladepoint",
    "tslgame",
    "overwatch",
    "apex",
    "minecraft",
    "fortnite",
    "eldenring",
    "blackmyth",
    "b1-win64",
    "starrail",
    "zenless",
    "wechatappex",
)


def is_foreground_game_process() -> bool:
    """<1ms 判断当前前台窗口是否为游戏客户端/对局进程，用于自动开启 Game Fast Loop 与豁免防回退拦截。"""
    fg = get_foreground_window_info()
    exe = (fg.get("exe") or "").lower()
    title = (fg.get("title") or "").lower()
    if any(k in exe for k in _GAME_EXE_HINTS):
        return True
    if any(
        k in title
        for k in (
            "league of legends",
            "英雄联盟",
            "云顶",
            "teamfight",
            "tft",
            "金铲铲",
            "发条鸟",
            "跳一跳",
            "训练模式",
            "valorant",
            "dota",
        )
    ):
        return True
    return False


def format_os_context_line(
    monitor: Optional[MonitorRect] = None,
    frame_width: int = 0,
    frame_height: int = 0,
    coord_mode: str = "pixel",
) -> str:
    """格式化单行系统感知文本，注入动态 user_text 末尾以保持 Prefix Cache 热命中（与截图坐标系严格统一）。"""
    fg = get_foreground_window_info()
    cur = get_cursor_info(monitor=monitor)
    exe = fg.get("exe") or "未知"
    title = (fg.get("title") or "").replace("\r", " ").replace("\n", " ")[:40]
    nx, ny = cur["norm"]
    px, py = cur["px"]
    fg_low = exe.lower()
    bg_wins = [
        f"{w['exe']}({w['title'][:12]})" if w["title"] else w["exe"]
        for w in list_running_windows(limit=6)
        if w["exe"].lower() != fg_low
    ]
    bg_part = f" | 后台已开=[{', '.join(bg_wins)}]"[:90] if bg_wins else ""
    if coord_mode == "pixel":
        if frame_width > 0 and frame_height > 0:
            cx_i = int(round(nx / 1000.0 * max(1, frame_width - 1)))
            cy_i = int(round(ny / 1000.0 * max(1, frame_height - 1)))
            return f'【系统感知】：前台应用={exe} | 窗口="{title}" | 鼠标当前位置=px[{cx_i},{cy_i}]{bg_part}'
        return f'【系统感知】：前台应用={exe} | 窗口="{title}" | 鼠标当前位置=px[{px},{py}]{bg_part}'
    return f'【系统感知】：前台应用={exe} | 窗口="{title}" | 鼠标当前位置=norm[{nx},{ny}]{bg_part}'


_BUILTIN_APPS: dict[str, str] = {
    "记事本": "notepad.exe",
    "notepad": "notepad.exe",
    "计算器": "calc.exe",
    "calc": "calc.exe",
    "画图": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "资源管理器": "explorer.exe",
    "文件管理器": "explorer.exe",
    "explorer": "explorer.exe",
    "终端": "cmd.exe",
    "cmd": "cmd.exe",
}

_APP_ALIASES: dict[str, list[str]] = {
    "网易云": ["网易云音乐", "cloudmusic"],
    "网易云音乐": ["网易云音乐", "cloudmusic"],
    "微信": ["微信", "wechat"],
    "剪映": ["剪映专业版", "jianying", "capcut"],
    "chrome": ["google chrome", "chrome"],
    "谷歌浏览器": ["google chrome", "chrome"],
    "edge": ["microsoft edge", "msedge"],
    "qq": ["qq", "tencent qq"],
    "wps": ["wps", "wps office"],
    "vscode": ["visual studio code", "code"],
    "steam": ["steam"],
    "b站": ["哔哩哔哩", "bilibili"],
    "哔哩哔哩": ["哔哩哔哩", "bilibili"],
}


_START_APPS_CACHE: tuple[float, list[tuple[str, str]]] = (0.0, [])


def _get_start_apps_cached(ttl_sec: float = 120.0) -> list[tuple[str, str]]:
    """查询并缓存 Windows 开始菜单全量应用（含微软商店 UWP 与 Win32）。"""
    global _START_APPS_CACHE
    ts, apps = _START_APPS_CACHE
    if apps and (time.monotonic() - ts) < ttl_sec:
        return apps
    try:
        cmd = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=4.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw = (proc.stdout or "").strip()
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                parsed = [parsed]
            out: list[tuple[str, str]] = []
            for row in parsed:
                if isinstance(row, dict):
                    nm = str(row.get("Name") or "").strip()
                    aid = str(row.get("AppID") or "").strip()
                    if nm and aid:
                        out.append((nm, aid))
            if out:
                _START_APPS_CACHE = (time.monotonic(), out)
                return out
    except Exception:
        pass
    return apps


_IGNORED_SHELL_EXES = frozenset(
    {"explorer", "cmd", "powershell", "pwsh", "windowsterminal", "conhost"}
)


def list_running_windows(limit: int = 8) -> list[dict[str, str]]:
    """<1ms 通用枚举本机当前可见主窗口列表（按 exe 去重取最大主窗），供主机零白名单直接切窗。"""
    results: list[dict[str, str]] = []
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self_pid = os.getpid()
        by_exe: dict[str, tuple[int, str, str]] = {}
        wnd_enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum_cb(hwnd_val: int, _lparam: int) -> bool:
            hwnd = wintypes.HWND(hwnd_val)
            if not user32.IsWindowVisible(hwnd):
                return True
            tlen = int(user32.GetWindowTextLengthW(hwnd) or 0)
            if tlen <= 0:
                return True
            ex_style = int(user32.GetWindowLongW(hwnd, -20) or 0)
            if ex_style & 0x00000080:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) == self_pid or not pid.value:
                return True
            exe_name = ""
            exe_stem = ""
            hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if hproc:
                try:
                    size = wintypes.DWORD(512)
                    exe_buf = ctypes.create_unicode_buffer(512)
                    if kernel32.QueryFullProcessImageNameW(hproc, 0, exe_buf, ctypes.byref(size)):
                        full_path = (exe_buf.value or "").strip()
                        if full_path:
                            exe_name = Path(full_path).name
                            exe_stem = Path(full_path).stem.lower()
                finally:
                    kernel32.CloseHandle(hproc)
            if not exe_stem or exe_stem in _IGNORED_SHELL_EXES:
                return True
            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
            title = (tbuf.value or "").replace("\r", " ").replace("\n", " ").strip()
            if not title:
                return True
            rect = wintypes.RECT()
            area = 0
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                area = max(0, int(rect.right - rect.left)) * max(0, int(rect.bottom - rect.top))
            prev = by_exe.get(exe_stem)
            if prev is None or area > prev[0]:
                by_exe[exe_stem] = (area, exe_name, title[:28])
            return True

        user32.EnumWindows(wnd_enum_proc(_enum_cb), 0)
        ordered = sorted(by_exe.values(), key=lambda x: -x[0])[: max(1, int(limit))]
        results = [{"exe": nm, "title": tt} for _, nm, tt in ordered]
    except Exception:
        pass
    return results


def _activate_running_window(candidates: list[str], dry_run: bool = False) -> Optional[dict[str, Any]]:
    """Step 0: <5ms 枚举并前置唤醒已运行的目标顶层窗口，避免重复走开始菜单冷启动。"""
    if not candidates:
        return None
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self_pid = os.getpid()
        matches: list[tuple[int, int, int, str, str]] = []
        wnd_enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _enum_cb(hwnd_val: int, _lparam: int) -> bool:
            hwnd = wintypes.HWND(hwnd_val)
            if not user32.IsWindowVisible(hwnd):
                return True
            tlen = int(user32.GetWindowTextLengthW(hwnd) or 0)
            if tlen <= 0:
                return True
            ex_style = int(user32.GetWindowLongW(hwnd, -20) or 0)
            if ex_style & 0x00000080:  # WS_EX_TOOLWINDOW
                return True

            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) == self_pid:
                return True

            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
            title = (tbuf.value or "").strip()
            if not title:
                return True
            title_low = title.lower()

            exe_name = ""
            exe_stem = ""
            if pid.value:
                hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
                if hproc:
                    try:
                        size = wintypes.DWORD(512)
                        exe_buf = ctypes.create_unicode_buffer(512)
                        if kernel32.QueryFullProcessImageNameW(hproc, 0, exe_buf, ctypes.byref(size)):
                            full_path = (exe_buf.value or "").strip()
                            if full_path:
                                exe_name = Path(full_path).name
                                exe_stem = Path(full_path).stem.lower()
                    finally:
                        kernel32.CloseHandle(hproc)

            prio: Optional[int] = None
            if exe_stem and any(exe_stem == cand for cand in candidates):
                prio = 0
            elif exe_stem and exe_stem not in _IGNORED_SHELL_EXES and any(
                len(cand) >= 4 and cand in exe_stem for cand in candidates
            ):
                prio = 1
            elif exe_stem not in _IGNORED_SHELL_EXES and any(
                title_low == cand or cand in title_low for cand in candidates
            ):
                prio = 2

            if prio is not None:
                rect = wintypes.RECT()
                area = 0
                if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    area = max(0, int(rect.right - rect.left)) * max(0, int(rect.bottom - rect.top))
                matches.append((prio, -area, int(hwnd_val), exe_name or title[:30], title))
            return True

        cb = wnd_enum_proc(_enum_cb)
        user32.EnumWindows(cb, 0)
        if not matches:
            return None

        matches.sort(key=lambda x: (x[0], x[1]))
        _, _, best_hwnd_val, best_name, best_title = matches[0]
        if not dry_run:
            best_hwnd = wintypes.HWND(best_hwnd_val)
            if user32.IsIconic(best_hwnd):
                user32.ShowWindow(best_hwnd, 9)  # SW_RESTORE
            else:
                user32.ShowWindow(best_hwnd, 5)  # SW_SHOW
            fg_hwnd = user32.GetForegroundWindow()
            cur_tid = wintypes.DWORD(kernel32.GetCurrentThreadId())
            fg_tid = wintypes.DWORD(user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0)
            target_tid = wintypes.DWORD(user32.GetWindowThreadProcessId(best_hwnd, None))
            attached_fg = False
            attached_tgt = False
            try:
                if fg_tid.value and fg_tid.value != cur_tid.value:
                    attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
                if target_tid.value and target_tid.value != cur_tid.value:
                    attached_tgt = bool(user32.AttachThreadInput(cur_tid, target_tid, True))
                user32.BringWindowToTop(best_hwnd)
                user32.SetForegroundWindow(best_hwnd)
            finally:
                if attached_tgt:
                    user32.AttachThreadInput(cur_tid, target_tid, False)
                if attached_fg:
                    user32.AttachThreadInput(cur_tid, fg_tid, False)
        return {
            "launched": True,
            "method": "activate_window",
            "name": best_name,
            "target": f"hwnd={best_hwnd_val}({best_title[:30]})",
        }
    except Exception:
        return None


def launch_app_smart(app_name: str, dry_run: bool = False) -> dict[str, Any]:
    """扫描已运行窗口、UWP/Win32 StartApps、开始菜单与桌面 .lnk 及内置命令，精准毫秒直启/唤醒目标应用。"""
    query = (app_name or "").strip()
    if not query:
        return {"launched": False, "reason": "软件名为空"}
    low = query.lower()

    candidates = [low]
    for alias_k, alias_vals in _APP_ALIASES.items():
        if alias_k in low or low in alias_k:
            for v in alias_vals:
                if v not in candidates:
                    candidates.append(v)

    # 0) 优先前置唤醒已在后台/最小化运行的目标窗口（<5ms）
    activated = _activate_running_window(candidates, dry_run=dry_run)
    if activated is not None:
        return activated

    for key, exe_cmd in _BUILTIN_APPS.items():
        if low == key or key in low:
            if not dry_run:
                os.startfile(exe_cmd)
            return {"launched": True, "method": "builtin", "name": key, "target": exe_cmd}

    # 1) 优先查 Get-StartApps（同时覆盖 UWP 商店版如网易云音乐与常规安装应用），严格完全匹配 + 最短名称优先
    app_matches: list[tuple[int, int, str, str]] = []
    for nm, aid in _get_start_apps_cached():
        nm_low = nm.lower()
        if any(nm_low == cand for cand in candidates):
            app_matches.append((0, len(nm), nm, aid))
        elif any(cand in nm_low for cand in candidates):
            app_matches.append((1, len(nm), nm, aid))
    if app_matches:
        app_matches.sort(key=lambda x: (x[0], x[1]))
        _, _, best_name, best_id = app_matches[0]
        if not dry_run:
            subprocess.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{best_id}"],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        return {"launched": True, "method": "start_app", "name": best_name, "target": best_id}

    # 2) 回退扫描桌面与开始菜单 .lnk（同样完全匹配优先 + 最短名称优先）
    search_dirs = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.path.expanduser("~")) / "Desktop",
        Path(r"C:\Users\Public\Desktop"),
    ]

    lnk_matches: list[tuple[int, int, Path]] = []
    for root in search_dirs:
        if not root.exists():
            continue
        try:
            for lnk in root.rglob("*.lnk"):
                stem_low = lnk.stem.lower()
                if any(stem_low == cand for cand in candidates):
                    lnk_matches.append((0, len(lnk.stem), lnk))
                elif any(cand in stem_low for cand in candidates):
                    lnk_matches.append((1, len(lnk.stem), lnk))
        except Exception:
            continue

    if lnk_matches:
        lnk_matches.sort(key=lambda x: (x[0], x[1]))
        hit = lnk_matches[0][2]
        if not dry_run:
            os.startfile(str(hit))
        return {"launched": True, "method": "shortcut", "name": hit.stem, "target": str(hit)}

    return {"launched": False, "reason": f"未找到 {query} 的本地应用或快捷方式"}
