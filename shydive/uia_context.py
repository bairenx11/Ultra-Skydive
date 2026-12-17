# -*- coding: utf-8 -*-
"""Windows UI Automation (UIA) 轻量控件语义树采集器（对齐 macOS Accessibility，带 90ms 预算与游戏自动跳过）。"""

from __future__ import annotations

import time
from typing import Any, Optional

from .os_context import is_foreground_game_process
from .screen_capture import MonitorRect

try:
    import uiautomation as auto  # type: ignore
except Exception:
    auto = None

_INTERACTIVE_TYPES = {
    "ButtonControl": "按钮",
    "EditControl": "输入框",
    "TabItemControl": "标签",
    "MenuItemControl": "菜单",
    "SliderControl": "滑块",
    "CheckBoxControl": "复选",
    "RadioButtonControl": "单选",
    "ComboBoxControl": "下拉",
    "HyperlinkControl": "链接",
    "ListItemControl": "列表项",
}


def collect_foreground_uia_controls(
    monitor: Optional[MonitorRect] = None,
    frame_width: int = 1280,
    frame_height: int = 720,
    coord_mode: str = "pixel",
    max_items: int = 48,
    max_depth: int = 8,
    timeout_ms: float = 120.0,
) -> list[dict[str, Any]]:
    """
    快速扫描当前前台窗口的可交互控件语义名与中心坐标：
    - 前台为游戏进程时 0ms 直接跳过；
    - 严格受 timeout_ms / max_depth / max_items 约束，绝不阻塞快执行器；
    - 后台线程自动初始化 COM，异常时安全返回空列表。
    """
    if auto is None or is_foreground_game_process():
        return []

    deadline = time.perf_counter() + max(0.02, float(timeout_ms) / 1000.0)
    m_left = int(monitor.left) if monitor is not None else 0
    m_top = int(monitor.top) if monitor is not None else 0
    m_w = max(1, int(monitor.width) if monitor is not None else 1920)
    m_h = max(1, int(monitor.height) if monitor is not None else 1080)
    fw = max(1, int(frame_width))
    fh = max(1, int(frame_height))

    results: list[dict[str, Any]] = []
    seen_pts: list[tuple[int, int]] = []

    try:
        with auto.UIAutomationInitializerInThread(debug=False):
            fg = auto.GetForegroundControl()
            if fg is None:
                return []

            queue: list[tuple[Any, int]] = [(fg, 0)]
            while queue and len(results) < max_items and time.perf_counter() < deadline:
                ctrl, depth = queue.pop(0)
                if depth > max_depth:
                    continue
                try:
                    ctype = ctrl.ControlTypeName
                    name = (ctrl.Name or "").strip()
                    if ctype in _INTERACTIVE_TYPES and name:
                        rect = ctrl.BoundingRectangle
                        rw = int(rect.right - rect.left)
                        rh = int(rect.bottom - rect.top)
                        if rw >= 6 and rh >= 6 and rw < m_w and rh < m_h:
                            cx_px = int((rect.left + rect.right) // 2)
                            cy_px = int((rect.top + rect.bottom) // 2)
                            if m_left <= cx_px <= m_left + m_w and m_top <= cy_px <= m_top + m_h:
                                if not any(abs(cx_px - sx) <= 10 and abs(cy_px - sy) <= 10 for sx, sy in seen_pts):
                                    seen_pts.append((cx_px, cy_px))
                                    nx = ((cx_px - m_left) / max(1, m_w - 1)) * 1000.0
                                    ny = ((cy_px - m_top) / max(1, m_h - 1)) * 1000.0
                                    if coord_mode == "pixel":
                                        out_x = int(round(nx / 1000.0 * max(1, fw - 1)))
                                        out_y = int(round(ny / 1000.0 * max(1, fh - 1)))
                                    else:
                                        out_x = int(round(nx))
                                        out_y = int(round(ny))
                                    short_name = name.replace("\n", " ").strip()[:16]
                                    results.append(
                                        {
                                            "role": _INTERACTIVE_TYPES[ctype],
                                            "name": short_name,
                                            "coord": [out_x, out_y],
                                        }
                                    )
                    if depth < max_depth and time.perf_counter() < deadline:
                        children = ctrl.GetChildren()
                        for ch in children[:28]:
                            queue.append((ch, depth + 1))
                except Exception:
                    continue
    except Exception:
        return []

    return results


def format_uia_context_line(
    monitor: Optional[MonitorRect] = None,
    frame_width: int = 1280,
    frame_height: int = 720,
    coord_mode: str = "pixel",
) -> str:
    """格式化单行紧凑 UIA 控件语义摘要，注入动态消息末尾（不破坏 Prefix Cache）。"""
    items = collect_foreground_uia_controls(
        monitor=monitor,
        frame_width=frame_width,
        frame_height=frame_height,
        coord_mode=coord_mode,
    )
    if not items:
        return ""
    parts = [f"{it['role']}:{it['name']}({it['coord'][0]},{it['coord'][1]})" for it in items]
    return "【前台控件语义(UIA，直接给出真实名称与中心坐标，防认错图标）】：\n" + " | ".join(parts)
