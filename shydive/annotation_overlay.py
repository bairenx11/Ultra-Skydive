# -*- coding: utf-8 -*-
"""Skydive 桌面透明矢量/SVG 教程批注与交互式画笔覆盖层。"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
from html import escape as html_escape
import io
import math
import re
import time
from typing import Any, Optional, Sequence
import uuid

from PyQt5.QtCore import QByteArray, QPoint, QPointF, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QImage,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QShortcut,
    QWidget,
)

WDA_EXCLUDEFROMCAPTURE = 0x11
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
DEFAULT_COLOR = "#0A84FF"
PALETTE_COLORS = ("#0A84FF", "#38BDF8", "#FF453A", "#FF9F0A", "#30D158")


def _get_display_affinity(widget: QWidget) -> int:
    try:
        hwnd = int(widget.winId())
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        aff = ctypes.c_uint(0)
        if user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(aff)):
            return int(aff.value)
    except Exception:
        pass
    return 0


def _exclude_from_capture(widget: QWidget) -> bool:
    """使透明批注层在 AI 后台截屏时自动隐身（必须在 WA_TranslucentBackground 之前调用，否则触发 Error 8）。"""
    try:
        if _get_display_affinity(widget) == WDA_EXCLUDEFROMCAPTURE:
            return True
        hwnd = int(widget.winId())
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        ret = bool(user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
        return ret and _get_display_affinity(widget) == WDA_EXCLUDEFROMCAPTURE
    except Exception:
        return False


def _set_win32_click_through(widget: QWidget, enabled: bool) -> None:
    """动态切换 WS_EX_TRANSPARENT 而不重建 HWND，确保 WDA_EXCLUDEFROMCAPTURE 永久保留。"""
    try:
        hwnd = int(widget.winId())
        user32 = ctypes.windll.user32
        ex_style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
        new_style = (ex_style | WS_EX_TRANSPARENT | WS_EX_LAYERED) if enabled else (ex_style & (~WS_EX_TRANSPARENT))
        if new_style != ex_style:
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
    except Exception:
        pass


def _clamp_norm(val: float) -> float:
    return max(0.0, min(1000.0, float(val)))


def _norm_pt(pt: Sequence[Any]) -> list[float]:
    return [_clamp_norm(pt[0]), _clamp_norm(pt[1])]


@dataclass
class AnnotationItem:
    """归一化坐标系 [0..1000] 下的桌面矢量批注元素。"""

    type: str = "rounded_highlight"  # rounded_highlight | hand_ring | circle | rect | pen | arrow | underline | textbox | custom_svg
    p: Optional[list[float]] = None
    p2: Optional[list[float]] = None
    r: Optional[float] = None
    rx: Optional[float] = None
    ry: Optional[float] = None
    size: Optional[float] = None
    bbox: Optional[list[float]] = None
    pts: list[list[float]] = field(default_factory=list)
    svg_path: str = ""
    svg_markup: str = ""
    mode: str = "once"
    text: str = ""
    sub: str = ""
    color: str = DEFAULT_COLOR
    stroke_width: float = 4.0
    refined: bool = False
    what: str = ""
    ttl_sec: float = 0.0  # >0 时自动淡出（如 AI 实时动作意图提示 1.6s 优雅淡出）
    item_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    created_at: float = field(default_factory=time.monotonic)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AnnotationItem":
        raw_type = str(data.get("type") or "rounded_highlight").strip().lower()
        valid_types = (
            "rounded_highlight",
            "hand_ring",
            "circle",
            "rect",
            "pen",
            "arrow",
            "underline",
            "textbox",
            "custom_svg",
        )
        if raw_type not in valid_types:
            raw_type = "rounded_highlight"

        p = _norm_pt(data["p"]) if isinstance(data.get("p"), (list, tuple)) and len(data["p"]) >= 2 else None
        p2 = _norm_pt(data["p2"]) if isinstance(data.get("p2"), (list, tuple)) and len(data["p2"]) >= 2 else None
        bbox = (
            [_clamp_norm(x) for x in data["bbox"][:4]]
            if isinstance(data.get("bbox"), (list, tuple)) and len(data["bbox"]) == 4
            else None
        )

        r = float(data["r"]) if data.get("r") is not None else None
        rx = float(data["rx"]) if data.get("rx") is not None else None
        ry = float(data["ry"]) if data.get("ry") is not None else None
        size = float(data["size"]) if data.get("size") is not None else None

        if bbox is not None:
            x1, y1, x2, y2 = min(bbox[0], bbox[2]), min(bbox[1], bbox[3]), max(bbox[0], bbox[2]), max(bbox[1], bbox[3])
            if p is None:
                p = [(x1 + x2) / 2.0, (y1 + y2) / 2.0]
            if raw_type == "rect" or (r is None and rx is None and ry is None and size is None and raw_type in ("circle", "hand_ring")):
                if rx is None:
                    rx = max(24.0, (x2 - x1) * 0.55)
                if ry is None:
                    ry = max(24.0, (y2 - y1) * 0.55)

        if raw_type in ("circle", "hand_ring") and r is None and rx is None and ry is None:
            r = 42.0
        if raw_type in ("rounded_highlight", "custom_svg") and size is None and r is None:
            size = 82.0

        raw_pts = data.get("pts")
        pts: list[list[float]] = []
        if isinstance(raw_pts, (list, tuple)):
            for pt in raw_pts:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    pts.append(_norm_pt(pt))

        color = str(data.get("color") or DEFAULT_COLOR).strip()
        if not QColor(color).isValid():
            color = DEFAULT_COLOR

        return cls(
            type=raw_type,
            p=p,
            p2=p2,
            r=r,
            rx=rx,
            ry=ry,
            size=size,
            bbox=bbox,
            pts=pts,
            svg_path=str(data.get("svg_path") or "").strip(),
            svg_markup=str(data.get("svg_markup") or "").strip(),
            mode=str(data.get("mode") or "once").strip().lower(),
            text=str(data.get("text") or "").strip(),
            sub=str(data.get("sub") or "").strip(),
            color=color,
            stroke_width=max(1.8, min(12.0, float(data.get("stroke_width") or 3.2))),
            refined=bool(data.get("refined", False)),
            what=str(data.get("what") or "").strip(),
            ttl_sec=max(0.0, float(data.get("ttl_sec") or (1.8 if str(data.get("mode") or "").lower() == "transient" else 0.0))),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "p": self.p,
            "p2": self.p2,
            "r": self.r,
            "rx": self.rx,
            "ry": self.ry,
            "size": self.size,
            "bbox": self.bbox,
            "pts": self.pts,
            "svg_path": self.svg_path,
            "svg_markup": self.svg_markup,
            "mode": self.mode,
            "text": self.text,
            "sub": self.sub,
            "color": self.color,
            "stroke_width": self.stroke_width,
            "refined": self.refined,
        }


_PATH_SAMPLES_CACHE: dict[tuple[Any, ...], list[QPointF]] = {}
_SVG_TOKEN_RE = re.compile(r"([MmLlHhVvQqCcZz])|(-?\d+(?:\.\d+)?)")


def _build_hand_circle_path(cx: float, cy: float, rx: float, ry: float, seed_val: int = 7) -> QPainterPath:
    """生成顺滑柔和的手绘荧光闭合圈（起收笔温和叠合 12°，无突兀甩尾）。"""
    path = QPainterPath()
    steps = 64
    start_deg = -15.0
    end_deg = 357.0
    for i in range(steps + 1):
        u = i / steps
        ang = math.radians(start_deg + (end_deg - start_deg) * u)
        wobble = 1.0 + 0.014 * math.sin(ang * 2.0 + seed_val) + 0.008 * math.cos(ang * 3.0 - seed_val * 0.5)
        px = cx + math.cos(ang) * rx * wobble
        py = cy + math.sin(ang) * ry * wobble
        if i == 0:
            path.moveTo(px, py)
        else:
            path.lineTo(px, py)
    return path


def _parse_svg_d_to_path(d_str: str, cx: float, cy: float, box_size: float) -> QPainterPath:
    """将 0..100 局部视口的 SVG path d 字符串精准缩放并贴放到屏幕像素中心 (cx, cy)。"""
    path = QPainterPath()
    tokens = _SVG_TOKEN_RE.findall(d_str or "")
    nums: list[float] = []
    cmd = ""
    sx0 = cx - box_size * 0.5
    sy0 = cy - box_size * 0.5
    scale = box_size / 100.0
    cur = QPointF(cx, cy)
    sub_start = cur

    def _to_px(vx: float, vy: float) -> QPointF:
        return QPointF(sx0 + vx * scale, sy0 + vy * scale)

    def _flush() -> None:
        nonlocal cur, sub_start
        if not cmd:
            return
        if cmd in ("M", "m"):
            idx = 0
            while idx + 1 < len(nums):
                pt = _to_px(nums[idx], nums[idx + 1]) if cmd == "M" else QPointF(cur.x() + nums[idx] * scale, cur.y() + nums[idx + 1] * scale)
                if idx == 0:
                    path.moveTo(pt)
                    sub_start = pt
                else:
                    path.lineTo(pt)
                cur = pt
                idx += 2
        elif cmd in ("L", "l"):
            idx = 0
            while idx + 1 < len(nums):
                pt = _to_px(nums[idx], nums[idx + 1]) if cmd == "L" else QPointF(cur.x() + nums[idx] * scale, cur.y() + nums[idx + 1] * scale)
                path.lineTo(pt)
                cur = pt
                idx += 2
        elif cmd in ("H", "h"):
            for x in nums:
                nx = sx0 + x * scale if cmd == "H" else cur.x() + x * scale
                cur = QPointF(nx, cur.y())
                path.lineTo(cur)
        elif cmd in ("V", "v"):
            for y in nums:
                ny = sy0 + y * scale if cmd == "V" else cur.y() + y * scale
                cur = QPointF(cur.x(), ny)
                path.lineTo(cur)
        elif cmd in ("Q", "q"):
            idx = 0
            while idx + 3 < len(nums):
                if cmd == "Q":
                    c1, ep = _to_px(nums[idx], nums[idx + 1]), _to_px(nums[idx + 2], nums[idx + 3])
                else:
                    c1 = QPointF(cur.x() + nums[idx] * scale, cur.y() + nums[idx + 1] * scale)
                    ep = QPointF(cur.x() + nums[idx + 2] * scale, cur.y() + nums[idx + 3] * scale)
                path.quadTo(c1, ep)
                cur = ep
                idx += 4
        elif cmd in ("C", "c"):
            idx = 0
            while idx + 5 < len(nums):
                if cmd == "C":
                    c1 = _to_px(nums[idx], nums[idx + 1])
                    c2 = _to_px(nums[idx + 2], nums[idx + 3])
                    ep = _to_px(nums[idx + 4], nums[idx + 5])
                else:
                    c1 = QPointF(cur.x() + nums[idx] * scale, cur.y() + nums[idx + 1] * scale)
                    c2 = QPointF(cur.x() + nums[idx + 2] * scale, cur.y() + nums[idx + 3] * scale)
                    ep = QPointF(cur.x() + nums[idx + 4] * scale, cur.y() + nums[idx + 5] * scale)
                path.cubicTo(c1, c2, ep)
                cur = ep
                idx += 6
        elif cmd in ("Z", "z"):
            path.closeSubpath()
            cur = sub_start
        nums.clear()

    for c_tok, n_tok in tokens:
        if c_tok:
            _flush()
            cmd = c_tok
            if cmd in ("Z", "z"):
                _flush()
                cmd = ""
        elif n_tok:
            nums.append(float(n_tok))
    _flush()
    return path


def _sample_cached_path(cache_key: tuple[Any, ...], full_path: QPainterPath, sample_count: int = 72) -> list[QPointF]:
    """预采样路径点表并缓存，避免每帧动画重复调用 pointAtPercent。"""
    cached = _PATH_SAMPLES_CACHE.get(cache_key)
    if cached is not None:
        return cached
    if len(_PATH_SAMPLES_CACHE) > 256:
        _PATH_SAMPLES_CACHE.clear()
    pts: list[QPointF] = []
    if not full_path.isEmpty():
        for i in range(sample_count + 1):
            pts.append(full_path.pointAtPercent(i / sample_count))
    _PATH_SAMPLES_CACHE[cache_key] = pts
    return pts


def _subpath_from_samples(samples: Sequence[QPointF], full_path: QPainterPath, frac: float) -> QPainterPath:
    f = max(0.0, min(1.0, frac))
    if f >= 0.999 or not samples:
        return full_path
    if f <= 0.005:
        return QPainterPath()
    count = max(2, int(round((len(samples) - 1) * f)) + 1)
    sub = QPainterPath()
    sub.moveTo(samples[0])
    for pt in samples[1:count]:
        sub.lineTo(pt)
    return sub


def _build_smooth_pen_path(points: Sequence[QPointF]) -> QPainterPath:
    """使用二次贝塞尔平滑连接画笔点列。"""
    path = QPainterPath()
    if not points:
        return path
    path.moveTo(points[0])
    if len(points) == 1:
        path.lineTo(points[0].x() + 0.5, points[0].y() + 0.5)
        return path
    if len(points) == 2:
        path.lineTo(points[1])
        return path
    for i in range(1, len(points) - 1):
        mid_x = (points[i].x() + points[i + 1].x()) * 0.5
        mid_y = (points[i].y() + points[i + 1].y()) * 0.5
        path.quadTo(points[i], QPointF(mid_x, mid_y))
    path.lineTo(points[-1])
    return path


def _subpath_fraction(path: QPainterPath, frac: float) -> QPainterPath:
    """按长度比例 [0..1] 截取路径，实现落笔书写动画。"""
    f = max(0.0, min(1.0, frac))
    if f >= 0.999:
        return path
    if f <= 0.005:
        return QPainterPath()
    sub = QPainterPath()
    steps = max(12, int(60 * f))
    for i in range(steps + 1):
        pt = path.pointAtPercent((i / steps) * f)
        if i == 0:
            sub.moveTo(pt)
        else:
            sub.lineTo(pt)
    return sub


def _draw_neon_stroke(
    painter: QPainter,
    path: QPainterPath,
    color_hex: str,
    base_width: float = 4.0,
    opacity_scale: float = 1.0,
    four_layers: bool = True,
) -> None:
    """绘制多层荧光霓虹笔触（4 层：广柔光晕 / 中层霓虹 / 主笔触 / 高光芯）。"""
    if path.isEmpty():
        return
    base = QColor(color_hex)
    layers = (
        [
            (base_width * 4.5, base, int(38 * opacity_scale)),
            (base_width * 2.5, base, int(95 * opacity_scale)),
            (base_width, base, int(245 * opacity_scale)),
            (max(1.2, base_width * 0.38), QColor("#E0F2FE"), int(210 * opacity_scale)),
        ]
        if four_layers
        else [
            (base_width * 3.2, base, int(48 * opacity_scale)),
            (base_width * 1.8, base, int(115 * opacity_scale)),
            (base_width, QColor("#E0F2FE"), int(240 * opacity_scale)),
        ]
    )
    painter.setBrush(Qt.NoBrush)
    for width, col, alpha in layers:
        c = QColor(col)
        c.setAlpha(max(0, min(255, alpha)))
        pen = QPen(c, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        painter.drawPath(path)


def _draw_glass_textbox(
    painter: QPainter,
    anchor_x: float,
    anchor_y: float,
    text: str,
    sub: str,
    accent_hex: str,
    canvas_w: float,
    canvas_h: float,
    anchor_top_y: Optional[float] = None,
    anchor_bottom_y: Optional[float] = None,
    alpha_scale: float = 1.0,
    y_offset: float = 0.0,
    show_connector: bool = True,
) -> None:
    """绘制正版 Skydive 风格极简磨砂玻璃药丸卡片（深曜石磨砂底 + 1px 苹果风细白高光边 + 柔和环境影）。"""
    if not text and not sub:
        return

    painter.save()
    font_main = QFont("Microsoft YaHei UI", 11, QFont.DemiBold)
    font_sub = QFont("Microsoft YaHei UI", 9, QFont.Normal)
    fm_main = QFontMetricsF(font_main)
    fm_sub = QFontMetricsF(font_sub)

    text_w = fm_main.horizontalAdvance(text) if text else 0.0
    sub_w = fm_sub.horizontalAdvance(sub) if sub else 0.0
    pad_x = 15.0
    dot_space = 16.0
    box_w = max(96.0, min(canvas_w - 32.0, max(text_w, sub_w) + pad_x * 2 + dot_space))
    line_h_main = fm_main.height()
    line_h_sub = fm_sub.height() if sub else 0.0
    box_h = 16.0 + line_h_main + (line_h_sub + 3.0 if sub else 0.0)
    radius = min(18.0, box_h * 0.5) if not sub else 14.0

    # 卡片水平居中于锚点，自动防出屏裁切
    card_x = max(12.0, min(canvas_w - box_w - 12.0, anchor_x - box_w * 0.5))
    flipped_above = False
    card_y = anchor_y + y_offset
    if card_y + box_h > canvas_h - 14.0 and anchor_top_y is not None:
        card_y = max(12.0, anchor_top_y - box_h - 12.0 - y_offset)
        flipped_above = True
    else:
        card_y = max(12.0, min(canvas_h - box_h - 12.0, card_y))

    card_rect = QRectF(card_x, card_y, box_w, box_h)

    # 1. 极简细引导线 + 微光锚点
    if show_connector and anchor_top_y is not None:
        conn_x = max(card_x + 16.0, min(card_x + box_w - 16.0, anchor_x))
        if not flipped_above:
            start_y = (anchor_bottom_y + 3.0) if anchor_bottom_y is not None else (anchor_y - 10.0)
            p_start = QPointF(conn_x, start_y)
            p_end = QPointF(conn_x, card_y)
        else:
            p_start = QPointF(conn_x, anchor_top_y + 2.0)
            p_end = QPointF(conn_x, card_y + box_h)
        conn_col = QColor(accent_hex)
        conn_col.setAlpha(int(165 * alpha_scale))
        painter.setPen(QPen(conn_col, 1.5, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(p_start, p_end)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(255, 255, 255, int(230 * alpha_scale)))
        painter.drawEllipse(p_start, 2.3, 2.3)

    # 2. 柔和多层苹果风环境阴影（无刺眼霓虹蓝晕）
    for spread, dy, a in ((10.0, 5.0, 22), (5.0, 3.0, 38), (2.0, 1.0, 46)):
        sc = QColor(0, 0, 0, int(a * alpha_scale))
        painter.setPen(Qt.NoPen)
        painter.setBrush(sc)
        painter.drawRoundedRect(card_rect.adjusted(-spread * 0.6, -spread * 0.3 + dy, spread * 0.6, spread * 0.6 + dy), radius + 2.0, radius + 2.0)

    # 3. 深曜石半透明磨砂底 + 1px 苹果风细白高光边
    bg_col = QColor(20, 22, 28, int(226 * alpha_scale))
    painter.setBrush(bg_col)
    painter.setPen(QPen(QColor(255, 255, 255, int(46 * alpha_scale)), 1.1))
    painter.drawRoundedRect(card_rect, radius, radius)

    # 4. 左侧 Skydive 蓝脉冲圆点
    dot_cx = card_x + 15.0
    dot_cy = card_y + 8.0 + line_h_main * 0.5
    painter.setPen(Qt.NoPen)
    dot_glow = QColor(accent_hex)
    dot_glow.setAlpha(int(70 * alpha_scale))
    painter.setBrush(dot_glow)
    painter.drawEllipse(QPointF(dot_cx, dot_cy), 6.0, 6.0)
    dot_core = QColor(accent_hex)
    dot_core.setAlpha(int(245 * alpha_scale))
    painter.setBrush(dot_core)
    painter.drawEllipse(QPointF(dot_cx, dot_cy), 3.3, 3.3)

    # 5. 标题与副标题文本
    text_x = card_x + 26.0
    painter.setFont(font_main)
    painter.setPen(QColor(250, 250, 252, int(248 * alpha_scale)))
    title_rect = QRectF(text_x, card_y + 8.0, box_w - 34.0, line_h_main + 2.0)
    painter.drawText(title_rect, Qt.AlignLeft | Qt.AlignVCenter, text)

    if sub:
        painter.setFont(font_sub)
        painter.setPen(QColor(174, 184, 200, int(220 * alpha_scale)))
        sub_rect = QRectF(text_x, card_y + 10.0 + line_h_main, box_w - 34.0, line_h_sub + 2.0)
        painter.drawText(sub_rect, Qt.AlignLeft | Qt.AlignVCenter, sub)

    painter.restore()


def _resolve_circle_px(item: AnnotationItem, width: float, height: float) -> tuple[float, float, float, float]:
    if item.p is not None:
        cx = (item.p[0] / 1000.0) * width
        cy = (item.p[1] / 1000.0) * height
    elif item.bbox is not None:
        cx = ((item.bbox[0] + item.bbox[2]) * 0.5 / 1000.0) * width
        cy = ((item.bbox[1] + item.bbox[3]) * 0.5 / 1000.0) * height
    else:
        cx, cy = width * 0.5, height * 0.5

    if item.rx is not None and item.ry is not None:
        rx = max(20.0, (item.rx / 1000.0) * width)
        ry = max(20.0, (item.ry / 1000.0) * height)
    else:
        r_norm = item.r if item.r is not None else 38.0
        radius = max(22.0, (r_norm / 1000.0) * height)
        rx = radius
        ry = radius
    return cx, cy, rx, ry


def paint_annotations(
    painter: QPainter,
    items: Sequence[AnnotationItem],
    width: float,
    height: float,
    now_mono: Optional[float] = None,
    override_progress: Optional[float] = None,
) -> None:
    """核心统一渲染入口：桌面实时透明窗口与离屏合成 PNG 共用同一套 QPainter 逻辑。"""
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)

    t_now = time.monotonic() if now_mono is None else now_mono

    for idx, item in enumerate(items):
        elapsed = max(0.0, t_now - item.created_at) if override_progress is None else (override_progress * 1.2)
        # 支持 transient 瞬态意图指示器平滑淡出（0.40s Cubic Ease-Out 淡出）
        fade_out = 1.0
        if override_progress is None and item.ttl_sec > 0.0:
            rem = item.ttl_sec - elapsed
            if rem <= 0.0:
                continue
            if rem < 0.40:
                fade_out = max(0.0, min(1.0, rem / 0.40))
        t_raw = min(1.0, elapsed / 0.36) if override_progress is None else max(0.0, min(1.0, override_progress))
        # Cubic Ease-Out：起笔疾驰、收笔丝滑缓停
        draw_frac = 1.0 - ((1.0 - t_raw) ** 3)
        pulse = (1.0 + 0.05 * math.sin((t_now - item.created_at) * 3.0) if t_raw >= 0.99 and override_progress is None else 1.0) * fade_out

        # 毛玻璃卡片紧跟入场（0.16s -> 0.48s）并同步跟随淡出
        if override_progress is not None:
            card_alpha = max(0.0, min(1.0, override_progress))
            card_y_off = 0.0
        else:
            card_t = max(0.0, min(1.0, (elapsed - 0.16) / 0.32))
            card_alpha = (1.0 - ((1.0 - card_t) ** 2)) * fade_out
            card_y_off = (1.0 - min(1.0, card_t)) * 6.0

        if item.type in ("rounded_highlight", "circle", "hand_ring"):
            cx, cy, rx, ry = _resolve_circle_px(item, width, height)
            if item.type == "rounded_highlight":
                side = (item.size / 1000.0) * height if item.size is not None else max(rx * 2.1, 78.0)
                half = max(32.0, side * 0.5)
                rx_eff, ry_eff = half, half
                rect_hl = QRectF(cx - half, cy - half, half * 2.0, half * 2.0)
                # Skydive 标志性内部极淡氤氲玻璃填充
                fill_c = QColor(item.color)
                fill_c.setAlpha(int(24 * draw_frac * fade_out))
                painter.setPen(Qt.NoPen)
                painter.setBrush(fill_c)
                painter.drawRoundedRect(rect_hl, 16.0, 16.0)
                full_path = QPainterPath()
                full_path.addRoundedRect(rect_hl, 16.0, 16.0)
            else:
                rx_eff, ry_eff = rx, ry
                seed = sum(ord(c) for c in item.item_id) + idx * 13
                full_path = _build_hand_circle_path(cx, cy, rx, ry, seed_val=seed)

            samples = _sample_cached_path(
                (item.item_id, item.type, round(width), round(height), round(cx, 1), round(cy, 1), round(rx_eff, 1)),
                full_path,
            )
            anim_path = _subpath_from_samples(samples, full_path, draw_frac)
            _draw_neon_stroke(
                painter,
                anim_path,
                item.color,
                base_width=item.stroke_width,
                opacity_scale=min(1.0, 0.94 * pulse),
                four_layers=True,
            )
            if 0.02 < draw_frac < 0.98 and not anim_path.isEmpty():
                tip = anim_path.currentPosition()
                painter.setPen(Qt.NoPen)
                tip_glow = QColor(item.color)
                tip_glow.setAlpha(155)
                painter.setBrush(tip_glow)
                painter.drawEllipse(tip, 8.0, 8.0)
                painter.setBrush(QColor(255, 255, 255, 245))
                painter.drawEllipse(tip, 3.2, 3.2)

            if (item.text or item.sub) and card_alpha > 0.02:
                _draw_glass_textbox(
                    painter,
                    anchor_x=cx,
                    anchor_y=cy + ry_eff + 26.0,
                    text=item.text,
                    sub=item.sub,
                    accent_hex=item.color,
                    canvas_w=width,
                    canvas_h=height,
                    anchor_top_y=cy - ry_eff,
                    anchor_bottom_y=cy + ry_eff,
                    alpha_scale=card_alpha,
                    y_offset=card_y_off,
                    show_connector=True,
                )

        elif item.type == "underline":
            cx, cy, rx, ry = _resolve_circle_px(item, width, height)
            span = max(36.0, rx)
            y_line = cy + ry * 0.72
            u_path = QPainterPath()
            u_path.moveTo(cx - span, y_line)
            u_path.quadTo(QPointF(cx, y_line + 8.0), QPointF(cx + span, y_line))
            samples = _sample_cached_path(
                (item.item_id, "underline", round(width), round(height), round(cx, 1), round(cy, 1)),
                u_path,
                sample_count=36,
            )
            _draw_neon_stroke(
                painter,
                _subpath_from_samples(samples, u_path, draw_frac),
                item.color,
                base_width=item.stroke_width + 0.5,
                four_layers=False,
            )
            if (item.text or item.sub) and card_alpha > 0.02:
                _draw_glass_textbox(
                    painter,
                    anchor_x=cx,
                    anchor_y=y_line + 24.0,
                    text=item.text,
                    sub=item.sub,
                    accent_hex=item.color,
                    canvas_w=width,
                    canvas_h=height,
                    anchor_top_y=cy - ry,
                    anchor_bottom_y=y_line + 4.0,
                    alpha_scale=card_alpha,
                    y_offset=card_y_off,
                    show_connector=True,
                )

        elif item.type == "custom_svg":
            cx, cy, rx, ry = _resolve_circle_px(item, width, height)
            box_side = max(48.0, (item.size / 1000.0) * height if item.size is not None else max(rx * 2.0, 92.0))
            if item.svg_markup:
                renderer = QSvgRenderer(QByteArray(item.svg_markup.encode("utf-8")))
                if renderer.isValid():
                    painter.save()
                    painter.setOpacity(max(0.15, draw_frac))
                    renderer.render(painter, QRectF(cx - box_side * 0.5, cy - box_side * 0.5, box_side, box_side))
                    painter.restore()
            elif item.svg_path:
                cpath = _parse_svg_d_to_path(item.svg_path, cx, cy, box_side)
                samples = _sample_cached_path(
                    (item.item_id, "custom_svg", round(width), round(height), round(cx, 1), round(cy, 1)),
                    cpath,
                )
                _draw_neon_stroke(
                    painter,
                    _subpath_from_samples(samples, cpath, draw_frac),
                    item.color,
                    base_width=item.stroke_width,
                    four_layers=True,
                )
            if (item.text or item.sub) and card_alpha > 0.02:
                _draw_glass_textbox(
                    painter,
                    anchor_x=cx,
                    anchor_y=cy + box_side * 0.5 + 26.0,
                    text=item.text,
                    sub=item.sub,
                    accent_hex=item.color,
                    canvas_w=width,
                    canvas_h=height,
                    anchor_top_y=cy - box_side * 0.5,
                    anchor_bottom_y=cy + box_side * 0.5,
                    alpha_scale=card_alpha,
                    y_offset=card_y_off,
                    show_connector=True,
                )

        elif item.type == "rect":
            if item.bbox is not None:
                x1 = (min(item.bbox[0], item.bbox[2]) / 1000.0) * width
                y1 = (min(item.bbox[1], item.bbox[3]) / 1000.0) * height
                x2 = (max(item.bbox[0], item.bbox[2]) / 1000.0) * width
                y2 = (max(item.bbox[1], item.bbox[3]) / 1000.0) * height
            elif item.p is not None and item.p2 is not None:
                x1, x2 = sorted([(item.p[0] / 1000.0) * width, (item.p2[0] / 1000.0) * width])
                y1, y2 = sorted([(item.p[1] / 1000.0) * height, (item.p2[1] / 1000.0) * height])
            else:
                cx, cy, rx, ry = _resolve_circle_px(item, width, height)
                x1, y1, x2, y2 = cx - rx, cy - ry, cx + rx, cy + ry

            rect_path = QPainterPath()
            rect_path.addRoundedRect(QRectF(x1, y1, max(24.0, x2 - x1), max(24.0, y2 - y1)), 12.0, 12.0)
            _draw_neon_stroke(
                painter,
                _subpath_fraction(rect_path, draw_frac),
                item.color,
                base_width=item.stroke_width,
                four_layers=True,
            )
            if (item.text or item.sub) and card_alpha > 0.02:
                _draw_glass_textbox(
                    painter,
                    anchor_x=(x1 + x2) * 0.5,
                    anchor_y=y2 + 14.0,
                    text=item.text,
                    sub=item.sub,
                    accent_hex=item.color,
                    canvas_w=width,
                    canvas_h=height,
                    anchor_top_y=y1,
                    alpha_scale=card_alpha,
                    y_offset=card_y_off,
                    show_connector=True,
                )

        elif item.type == "pen":
            raw_pts = item.pts or ([item.p] if item.p else [])
            qpts = [QPointF((pt[0] / 1000.0) * width, (pt[1] / 1000.0) * height) for pt in raw_pts]
            pen_path = _build_smooth_pen_path(qpts)
            _draw_neon_stroke(
                painter,
                _subpath_fraction(pen_path, draw_frac),
                item.color,
                base_width=item.stroke_width,
                four_layers=False,
            )
            if (item.text or item.sub) and qpts and card_alpha > 0.02:
                last_pt = qpts[-1]
                _draw_glass_textbox(
                    painter,
                    anchor_x=last_pt.x(),
                    anchor_y=last_pt.y() + 14.0,
                    text=item.text,
                    sub=item.sub,
                    accent_hex=item.color,
                    canvas_w=width,
                    canvas_h=height,
                    anchor_top_y=last_pt.y() - 10.0,
                    alpha_scale=card_alpha,
                    y_offset=card_y_off,
                    show_connector=False,
                )

        elif item.type == "arrow":
            if item.p is None or item.p2 is None:
                continue
            p1 = QPointF((item.p[0] / 1000.0) * width, (item.p[1] / 1000.0) * height)
            p2 = QPointF((item.p2[0] / 1000.0) * width, (item.p2[1] / 1000.0) * height)
            dx, dy = p2.x() - p1.x(), p2.y() - p1.y()
            dist = math.hypot(dx, dy)
            if dist < 4.0:
                continue
            # 柔和微弯弧线控制点
            nx_perp, ny_perp = -dy / dist, dx / dist
            ctrl = QPointF(
                (p1.x() + p2.x()) * 0.5 + nx_perp * min(38.0, dist * 0.12),
                (p1.y() + p2.y()) * 0.5 + ny_perp * min(38.0, dist * 0.12),
            )
            arrow_path = QPainterPath()
            arrow_path.moveTo(p1)
            arrow_path.quadTo(ctrl, p2)
            anim_arrow = _subpath_fraction(arrow_path, draw_frac)
            _draw_neon_stroke(
                painter,
                anim_arrow,
                item.color,
                base_width=item.stroke_width,
                four_layers=False,
            )
            if draw_frac > 0.35 and not anim_arrow.isEmpty():
                tip = anim_arrow.currentPosition()
                ang = math.atan2(tip.y() - ctrl.y(), tip.x() - ctrl.x())
                head_len = 14.0 + item.stroke_width * 0.9
                wing = math.radians(26.0)
                w1 = QPointF(tip.x() - head_len * math.cos(ang - wing), tip.y() - head_len * math.sin(ang - wing))
                w2 = QPointF(tip.x() - head_len * math.cos(ang + wing), tip.y() - head_len * math.sin(ang + wing))
                head = QPainterPath()
                head.moveTo(tip)
                head.lineTo(w1)
                head.lineTo(w2)
                head.closeSubpath()
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(item.color))
                painter.drawPath(head)
            if (item.text or item.sub) and card_alpha > 0.02:
                mid = arrow_path.pointAtPercent(0.5)
                _draw_glass_textbox(
                    painter,
                    anchor_x=mid.x(),
                    anchor_y=mid.y() + 14.0,
                    text=item.text,
                    sub=item.sub,
                    accent_hex=item.color,
                    canvas_w=width,
                    canvas_h=height,
                    anchor_top_y=mid.y() - 10.0,
                    alpha_scale=card_alpha,
                    y_offset=card_y_off,
                    show_connector=False,
                )

        elif item.type == "textbox":
            if item.p is None:
                continue
            tx = (item.p[0] / 1000.0) * width
            ty = (item.p[1] / 1000.0) * height
            _draw_glass_textbox(
                painter,
                anchor_x=tx,
                anchor_y=ty,
                text=item.text or "批注",
                sub=item.sub,
                accent_hex=item.color,
                canvas_w=width,
                canvas_h=height,
                anchor_top_y=None,
                alpha_scale=max(0.25, card_alpha),
                y_offset=card_y_off,
                show_connector=False,
            )

    painter.restore()


class InlineTextPopup(QWidget):
    """独立顶层输入框，用于在画笔模式下新建桌面教程文本框。"""

    submitted = pyqtSignal(str, int, int)

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        _exclude_from_capture(self)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedSize(290, 48)
        self._norm_x = 500
        self._norm_y = 500

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(6)

        self._edit = QLineEdit(self)
        self._edit.setPlaceholderText("输入教程标注文字，回车确认...")
        self._edit.setStyleSheet(
            """
            QLineEdit {
                background-color: rgba(15, 23, 42, 240);
                color: #F8FAFC;
                border: 1.5px solid #38BDF8;
                border-radius: 10px;
                padding: 5px 10px;
                font-size: 13px;
                font-family: "Microsoft YaHei UI";
            }
            """
        )
        self._edit.returnPressed.connect(self._on_submit)
        layout.addWidget(self._edit, 1)

        btn = QPushButton("添加", self)
        btn.setStyleSheet(
            """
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
        btn.clicked.connect(self._on_submit)
        layout.addWidget(btn)

        QShortcut(QKeySequence(Qt.Key_Escape), self, activated=self.hide)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        _exclude_from_capture(self)

    def popup_at(self, global_pos: QPoint, norm_x: int, norm_y: int) -> None:
        self._norm_x = norm_x
        self._norm_y = norm_y
        self._edit.clear()
        screen = QApplication.primaryScreen().availableGeometry()
        px = max(screen.left() + 8, min(screen.right() - self.width() - 8, global_pos.x() - self.width() // 2))
        py = max(screen.top() + 8, min(screen.bottom() - self.height() - 8, global_pos.y() + 12))
        self.move(px, py)
        self.show()
        self.raise_()
        self.activateWindow()
        self._edit.setFocus()

    def _on_submit(self) -> None:
        txt = self._edit.text().strip()
        self.hide()
        if txt:
            self.submitted.emit(txt, self._norm_x, self._norm_y)


class PenToolbarWidget(QWidget):
    """桌面画笔模式下的独立底部浮动工具条，实时显示鼠标坐标并切换工具。"""

    tool_changed = pyqtSignal(str)
    color_changed = pyqtSignal(str)
    undo_requested = pyqtSignal()
    clear_requested = pyqtSignal()
    done_requested = pyqtSignal()

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus
        )
        _exclude_from_capture(self)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        self._current_tool = "pen"
        self._current_color = PALETTE_COLORS[0]

        root = QHBoxLayout(self)
        root.setContentsMargins(10, 6, 10, 6)

        bar = QWidget(self)
        bar.setObjectName("PenBar")
        bar.setStyleSheet(
            """
            #PenBar {
                background-color: rgba(20, 22, 28, 232);
                border: 1px solid rgba(255, 255, 255, 48);
                border-radius: 22px;
            }
            QPushButton {
                background-color: rgba(255, 255, 255, 14);
                color: #F2F4F8;
                border: 1px solid rgba(255, 255, 255, 22);
                border-radius: 14px;
                padding: 5px 12px;
                font-size: 12px;
                font-family: "Microsoft YaHei UI";
            }
            QPushButton:checked {
                background-color: #0A84FF;
                color: #FFFFFF;
                border-color: rgba(255, 255, 255, 90);
            }
            QPushButton:hover { background-color: rgba(255, 255, 255, 32); }
            QLabel { color: #9CA3AF; font-size: 11px; font-family: "Consolas", "Microsoft YaHei UI"; }
            """
        )
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(12, 8, 12, 8)
        bl.setSpacing(6)

        self._tool_btns: dict[str, QPushButton] = {}
        for tid, label in (("pen", "画笔"), ("circle", "圈选"), ("arrow", "箭头"), ("textbox", "文本框")):
            btn = QPushButton(label, bar)
            btn.setCheckable(True)
            btn.setChecked(tid == self._current_tool)
            btn.clicked.connect(lambda _=False, t=tid: self._select_tool(t))
            bl.addWidget(btn)
            self._tool_btns[tid] = btn

        self._color_btns: dict[str, QPushButton] = {}
        for col in PALETTE_COLORS:
            cb = QPushButton("", bar)
            cb.setFixedSize(20, 20)
            cb.setToolTip(col)
            cb.clicked.connect(lambda _=False, c=col: self._select_color(c))
            bl.addWidget(cb)
            self._color_btns[col] = cb
        self._refresh_color_styles()

        self._coord_label = QLabel("norm[500,500] px[0,0]", bar)
        bl.addWidget(self._coord_label)

        for label, sig in (("撤销", self.undo_requested), ("清空", self.clear_requested)):
            b = QPushButton(label, bar)
            b.clicked.connect(sig.emit)
            bl.addWidget(b)

        done_btn = QPushButton("完成(Esc)", bar)
        done_btn.setStyleSheet("background-color: #059669; color: #FFFFFF; border: none;")
        done_btn.clicked.connect(self.done_requested.emit)
        bl.addWidget(done_btn)

        root.addWidget(bar)
        self.adjustSize()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        _exclude_from_capture(self)
        self.reposition_bottom_center()

    def reposition_bottom_center(self) -> None:
        self.adjustSize()
        screen = QApplication.primaryScreen().availableGeometry()
        x = screen.left() + (screen.width() - self.width()) // 2
        y = screen.bottom() - self.height() - 18
        self.move(x, y)

    def _select_tool(self, tid: str) -> None:
        self._current_tool = tid
        for k, b in self._tool_btns.items():
            b.setChecked(k == tid)
        self.tool_changed.emit(tid)

    def _select_color(self, col: str) -> None:
        self._current_color = col
        self._refresh_color_styles()
        self.color_changed.emit(col)

    def _refresh_color_styles(self) -> None:
        for col, btn in self._color_btns.items():
            border = "2.5px solid #FFFFFF" if col == self._current_color else "1px solid rgba(255,255,255,90)"
            btn.setStyleSheet(f"background-color: {col}; border: {border}; border-radius: 10px; padding: 0;")

    def update_cursor_coords(self, nx: int, ny: int, px: int, py: int) -> None:
        self._coord_label.setText(f"norm[{nx},{ny}] px[{px},{py}]")


class DesktopAnnotationOverlay(QWidget):
    """全屏透明矢量/SVG 教程指引与桌面手绘批注层（默认鼠标穿透，对 AI 截屏隐身）。"""

    interactive_changed = pyqtSignal(bool)

    def __init__(self) -> None:
        super().__init__(None)
        self._interactive = False
        self._items: list[AnnotationItem] = []
        self._active_tool = "pen"
        self._active_color = PALETTE_COLORS[0]
        self._drawing = False
        self._draft_pts: list[list[float]] = []
        self._draft_start: Optional[list[float]] = None
        self._draft_curr: Optional[list[float]] = None

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        _exclude_from_capture(self)
        _set_win32_click_through(self, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self._sync_screen_geometry()

        self._toolbar = PenToolbarWidget()
        self._toolbar.tool_changed.connect(self._on_tool_changed)
        self._toolbar.color_changed.connect(self._on_color_changed)
        self._toolbar.undo_requested.connect(self.undo_last)
        self._toolbar.clear_requested.connect(self.clear_annotations)
        self._toolbar.done_requested.connect(lambda: self.set_interactive(False))

        self._text_popup = InlineTextPopup()
        self._text_popup.submitted.connect(self._on_popup_text_submitted)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)  # 60FPS 丝滑入场动画
        self._anim_timer.timeout.connect(self._on_anim_tick)
        self._last_dirty_rect = QRect()
        self._last_esc_ts = 0.0

    def _apply_window_flags(self, interactive: bool) -> None:
        flags = Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        if not interactive:
            flags |= Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus
        self.setWindowFlags(flags)

    def _sync_screen_geometry(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is not None:
            self.setGeometry(screen.geometry())
        else:
            self.setGeometry(0, 0, 1920, 1080)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        _exclude_from_capture(self)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._anim_timer.stop()
        self._toolbar.close()
        self._text_popup.close()
        super().closeEvent(event)

    def _on_tool_changed(self, tool: str) -> None:
        self._active_tool = tool

    def _on_color_changed(self, color: str) -> None:
        self._active_color = color

    def _compute_dirty_rect(self) -> QRect:
        """计算批注所在局部脏矩形（扩 220px 包容发光和下方毛玻璃卡片），减少整屏重绘。"""
        if not self._items or self._interactive or self._drawing:
            return self.rect()
        w, h = float(self.width()), float(self.height())
        box = QRectF()
        for item in self._items:
            cx, cy, rx, ry = _resolve_circle_px(item, w, h)
            margin = max(rx, ry, (item.size or 82.0) / 1000.0 * h * 0.6) + 220.0
            if item.type == "pen" and item.pts:
                xs = [(pt[0] / 1000.0) * w for pt in item.pts]
                ys = [(pt[1] / 1000.0) * h for pt in item.pts]
                r = QRectF(min(xs) - 180, min(ys) - 100, max(xs) - min(xs) + 360, max(ys) - min(ys) + 260)
            elif item.type == "arrow" and item.p and item.p2:
                x1, y1 = (item.p[0] / 1000.0) * w, (item.p[1] / 1000.0) * h
                x2, y2 = (item.p2[0] / 1000.0) * w, (item.p2[1] / 1000.0) * h
                r = QRectF(min(x1, x2) - 180, min(y1, y2) - 100, abs(x2 - x1) + 360, abs(y2 - y1) + 260)
            else:
                r = QRectF(cx - margin, cy - margin, margin * 2.0, margin * 2.0)
            box = r if box.isNull() else box.united(r)
        return box.toAlignedRect().intersected(self.rect())

    def _on_anim_tick(self) -> None:
        now = time.monotonic()
        # 自动清理已完全淡出的 transient 瞬态意图指示器
        if self._items:
            alive = [it for it in self._items if it.ttl_sec <= 0.0 or (now - it.created_at) < it.ttl_sec]
            if len(alive) != len(self._items):
                self._items = alive
                if not self._items and not self._interactive and not self._drawing:
                    self._anim_timer.stop()
                    self.update()
                    self.hide()
                    return
        if self._items or self._drawing:
            in_intro = self._drawing or any(
                (now - it.created_at) < 1.0 or (it.ttl_sec > 0.0 and (it.ttl_sec - (now - it.created_at)) < 0.45)
                for it in self._items
            )
            desired_ms = 16 if in_intro else 45
            if self._anim_timer.interval() != desired_ms:
                self._anim_timer.setInterval(desired_ms)
            if self._interactive or self._drawing:
                self.update()
            else:
                dirty = self._compute_dirty_rect()
                merged = dirty.united(self._last_dirty_rect) if not self._last_dirty_rect.isNull() else dirty
                self._last_dirty_rect = dirty
                self.update(merged)
        else:
            self._anim_timer.stop()

    def get_items(self) -> list[dict[str, Any]]:
        return [it.to_dict() for it in self._items]

    def apply_command(self, cmd: dict[str, Any]) -> None:
        """应用 AI 或程序下发的透明批注指令。"""
        if bool(cmd.get("clear", False)):
            self._items.clear()
        raw_items = cmd.get("items")
        if isinstance(raw_items, list):
            for raw in raw_items:
                if isinstance(raw, dict):
                    self._items.append(AnnotationItem.from_dict(raw))

        self._sync_screen_geometry()
        if self._items or self._interactive:
            if not self.isVisible():
                self.show()
            _exclude_from_capture(self)
            self.raise_()
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        elif not self._interactive:
            self.hide()
        self.update()

    def clear_annotations(self) -> None:
        self._items.clear()
        self._drawing = False
        self._draft_pts.clear()
        self._draft_start = None
        self._draft_curr = None
        self.update()
        if not self._interactive:
            self._anim_timer.stop()
            self.hide()

    def undo_last(self) -> None:
        if self._items:
            self._items.pop()
            self.update()

    def set_interactive(self, enabled: bool) -> None:
        """通过 Win32 WS_EX_TRANSPARENT 切换桌面画笔模式，不重建 HWND，永久保留防截屏隐身。"""
        enabled = bool(enabled)
        if enabled == self._interactive:
            return
        self._interactive = enabled
        self._drawing = False
        self._draft_pts.clear()
        self._sync_screen_geometry()
        _set_win32_click_through(self, not enabled)
        self.setCursor(Qt.CrossCursor if enabled else Qt.ArrowCursor)

        if enabled:
            self.show()
            _exclude_from_capture(self)
            self.raise_()
            self.activateWindow()
            self.setFocus()
            self._toolbar.show()
            self._toolbar.raise_()
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        else:
            self._text_popup.hide()
            self._toolbar.hide()
            if self._items:
                self.show()
                _exclude_from_capture(self)
            else:
                self.hide()
        self.update()
        self.interactive_changed.emit(enabled)

    def _widget_pos_to_norm(self, pos: QPoint) -> tuple[int, int]:
        w = max(1, self.width() - 1)
        h = max(1, self.height() - 1)
        nx = int(round(max(0.0, min(1000.0, (pos.x() / w) * 1000.0))))
        ny = int(round(max(0.0, min(1000.0, (pos.y() / h) * 1000.0))))
        return nx, ny

    def _on_popup_text_submitted(self, text: str, nx: int, ny: int) -> None:
        self._items.append(
            AnnotationItem(type="textbox", p=[float(nx), float(ny)], text=text, color=self._active_color)
        )
        if not self._anim_timer.isActive():
            self._anim_timer.start()
        self.update()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._interactive and event.key() == Qt.Key_Z and (event.modifiers() & Qt.ControlModifier):
            self.undo_last()
            event.accept()
            return
        if event.key() == Qt.Key_Escape:
            now = time.monotonic()
            if (now - self._last_esc_ts) <= 0.45:
                # 对标 Skydive 双按 Esc 立刻清空所有透明批注并退出
                self.clear_annotations()
                self.set_interactive(False)
            elif self._interactive:
                self.set_interactive(False)
            self._last_esc_ts = now
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if not self._interactive:
            return
        nx, ny = self._widget_pos_to_norm(event.pos())
        if event.button() == Qt.RightButton or (
            event.button() == Qt.LeftButton and self._active_tool == "textbox"
        ):
            self._text_popup.popup_at(event.globalPos(), nx, ny)
            event.accept()
            return
        if event.button() == Qt.LeftButton:
            self._drawing = True
            self._draft_start = [float(nx), float(ny)]
            self._draft_curr = [float(nx), float(ny)]
            self._draft_pts = [[float(nx), float(ny)]]
            if not self._anim_timer.isActive():
                self._anim_timer.start()
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if not self._interactive:
            return
        nx, ny = self._widget_pos_to_norm(event.pos())
        gpos = event.globalPos()
        self._toolbar.update_cursor_coords(nx, ny, gpos.x(), gpos.y())
        if self._drawing and (event.buttons() & Qt.LeftButton):
            self._draft_curr = [float(nx), float(ny)]
            if self._active_tool == "pen":
                if not self._draft_pts or (
                    abs(self._draft_pts[-1][0] - nx) + abs(self._draft_pts[-1][1] - ny) >= 3
                ):
                    self._draft_pts.append([float(nx), float(ny)])
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if not self._interactive or event.button() != Qt.LeftButton or not self._drawing:
            return
        self._drawing = False
        nx, ny = self._widget_pos_to_norm(event.pos())
        self._draft_curr = [float(nx), float(ny)]

        if self._active_tool == "pen":
            if len(self._draft_pts) >= 2:
                self._items.append(
                    AnnotationItem(type="pen", pts=list(self._draft_pts), color=self._active_color)
                )
        elif self._active_tool == "circle" and self._draft_start is not None:
            sx, sy = self._draft_start
            rx = max(24.0, abs(nx - sx))
            ry = max(24.0, abs(ny - sy))
            self._items.append(
                AnnotationItem(
                    type="circle",
                    p=[(sx + nx) * 0.5, (sy + ny) * 0.5],
                    rx=rx * 0.5 if abs(nx - sx) > 30 else 38.0,
                    ry=ry * 0.5 if abs(ny - sy) > 30 else 38.0,
                    color=self._active_color,
                )
            )
        elif self._active_tool == "arrow" and self._draft_start is not None:
            self._items.append(
                AnnotationItem(
                    type="arrow",
                    p=list(self._draft_start),
                    p2=[float(nx), float(ny)],
                    color=self._active_color,
                )
            )
        self._draft_pts.clear()
        self._draft_start = None
        self._draft_curr = None
        self.update()
        event.accept()

    def _build_draft_preview(self) -> list[AnnotationItem]:
        if not self._drawing or self._draft_curr is None:
            return []
        if self._active_tool == "pen" and len(self._draft_pts) >= 2:
            return [AnnotationItem(type="pen", pts=self._draft_pts, color=self._active_color, created_at=0.0)]
        if self._active_tool == "circle" and self._draft_start is not None:
            sx, sy = self._draft_start
            cx, cy = self._draft_curr
            return [
                AnnotationItem(
                    type="circle",
                    p=[(sx + cx) * 0.5, (sy + cy) * 0.5],
                    rx=max(24.0, abs(cx - sx) * 0.5),
                    ry=max(24.0, abs(cy - sy) * 0.5),
                    color=self._active_color,
                    created_at=0.0,
                )
            ]
        if self._active_tool == "arrow" and self._draft_start is not None:
            return [
                AnnotationItem(
                    type="arrow",
                    p=self._draft_start,
                    p2=self._draft_curr,
                    color=self._active_color,
                    created_at=0.0,
                )
            ]
        return []

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        if self._interactive:
            # 交互画笔模式下给桌面铺一层极浅提示边框，清楚告知已接管绘制
            painter.fillRect(self.rect(), QColor(15, 23, 42, 18))
            painter.setPen(QPen(QColor(56, 189, 248, 120), 3.0))
            painter.drawRect(self.rect().adjusted(2, 2, -2, -2))
        render_items = list(self._items) + self._build_draft_preview()
        paint_annotations(painter, render_items, float(self.width()), float(self.height()))

    def to_svg(self, width: int = 1920, height: int = 1080) -> str:
        """导出当前全部批注为标准 SVG 矢量文档。"""
        parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}">',
            "<defs>",
            '  <filter id="skydive-glow" x="-30%" y="-30%" width="160%" height="160%">',
            '    <feGaussianBlur stdDeviation="4" result="blur"/>',
            '    <feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge>',
            "  </filter>",
            '  <linearGradient id="card-border" x1="0%" y1="0%" x2="100%" y2="100%">',
            '    <stop offset="0%" stop-color="#38BDF8"/>',
            '    <stop offset="100%" stop-color="#818CF8"/>',
            "  </linearGradient>",
            "</defs>",
        ]
        for idx, item in enumerate(self._items):
            col = html_escape(item.color)
            if item.type in ("rounded_highlight", "circle", "hand_ring"):
                cx, cy, rx, ry = _resolve_circle_px(item, float(width), float(height))
                if item.type == "rounded_highlight":
                    side = (item.size / 1000.0) * height if item.size is not None else max(rx * 2.1, 86.0)
                    half = max(36.0, side * 0.5)
                    ry_eff = half
                    parts.append(
                        f'<rect x="{cx - half:.1f}" y="{cy - half:.1f}" width="{half * 2.0:.1f}" height="{half * 2.0:.1f}" rx="18" '
                        f'fill="none" stroke="{col}" stroke-width="{item.stroke_width}" filter="url(#skydive-glow)"/>'
                    )
                else:
                    ry_eff = ry
                    steps = 48
                    d_cmds = []
                    for i in range(steps + 1):
                        ang = math.radians(-15.0 + 372.0 * (i / steps))
                        px = cx + math.cos(ang) * rx
                        py = cy + math.sin(ang) * ry
                        d_cmds.append(f"{'M' if i == 0 else 'L'}{px:.1f},{py:.1f}")
                    parts.append(
                        f'<path d="{" ".join(d_cmds)}" fill="none" stroke="{col}" stroke-width="{item.stroke_width}" '
                        f'stroke-linecap="round" filter="url(#skydive-glow)"/>'
                    )
                if item.text:
                    label = html_escape(item.text)
                    bw = max(130, len(item.text) * 18 + 44)
                    bx = max(12.0, min(width - bw - 12.0, cx - bw * 0.5))
                    by = cy + ry_eff + 26.0
                    parts.append(
                        f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bw}" height="38" rx="12" '
                        f'fill="rgba(15,23,42,0.9)" stroke="url(#card-border)" stroke-width="1.8"/>'
                    )
                    parts.append(
                        f'<text x="{bx + 26:.1f}" y="{by + 24:.1f}" fill="#F8FAFC" '
                        f'font-family="Microsoft YaHei UI, sans-serif" font-size="16" font-weight="bold">{label}</text>'
                    )
            elif item.type == "underline":
                cx, cy, rx, ry = _resolve_circle_px(item, float(width), float(height))
                span = max(36.0, rx)
                y_line = cy + ry * 0.72
                parts.append(
                    f'<path d="M{cx - span:.1f},{y_line:.1f} Q{cx:.1f},{y_line + 8.0:.1f} {cx + span:.1f},{y_line:.1f}" '
                    f'fill="none" stroke="{col}" stroke-width="{item.stroke_width}" stroke-linecap="round" filter="url(#skydive-glow)"/>'
                )
            elif item.type == "custom_svg" and item.svg_path:
                cx, cy, rx, ry = _resolve_circle_px(item, float(width), float(height))
                box_side = max(48.0, (item.size / 1000.0) * height if item.size is not None else 92.0)
                sc = box_side / 100.0
                parts.append(
                    f'<g transform="translate({cx - box_side * 0.5:.1f},{cy - box_side * 0.5:.1f}) scale({sc:.3f})">'
                    f'<path d="{html_escape(item.svg_path)}" fill="none" stroke="{col}" stroke-width="4" stroke-linecap="round" filter="url(#skydive-glow)"/></g>'
                )
            elif item.type == "rect":
                if item.bbox:
                    x1 = (min(item.bbox[0], item.bbox[2]) / 1000.0) * width
                    y1 = (min(item.bbox[1], item.bbox[3]) / 1000.0) * height
                    x2 = (max(item.bbox[0], item.bbox[2]) / 1000.0) * width
                    y2 = (max(item.bbox[1], item.bbox[3]) / 1000.0) * height
                    parts.append(
                        f'<rect x="{x1:.1f}" y="{y1:.1f}" width="{x2 - x1:.1f}" height="{y2 - y1:.1f}" rx="12" '
                        f'fill="none" stroke="{col}" stroke-width="{item.stroke_width}" filter="url(#skydive-glow)"/>'
                    )
            elif item.type == "pen" and item.pts:
                d_cmds = [
                    f"{'M' if i == 0 else 'L'}{(pt[0] / 1000.0) * width:.1f},{(pt[1] / 1000.0) * height:.1f}"
                    for i, pt in enumerate(item.pts)
                ]
                parts.append(
                    f'<path d="{" ".join(d_cmds)}" fill="none" stroke="{col}" stroke-width="{item.stroke_width}" '
                    f'stroke-linecap="round" stroke-linejoin="round" filter="url(#skydive-glow)"/>'
                )
            elif item.type == "arrow" and item.p and item.p2:
                x1, y1 = (item.p[0] / 1000.0) * width, (item.p[1] / 1000.0) * height
                x2, y2 = (item.p2[0] / 1000.0) * width, (item.p2[1] / 1000.0) * height
                parts.append(
                    f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                    f'stroke="{col}" stroke-width="{item.stroke_width}" stroke-linecap="round" filter="url(#skydive-glow)"/>'
                )
            elif item.type == "textbox" and item.p:
                tx, ty = (item.p[0] / 1000.0) * width, (item.p[1] / 1000.0) * height
                label = html_escape(item.text or "批注")
                bw = max(120, len(item.text or "批注") * 18 + 44)
                parts.append(
                    f'<rect x="{tx - bw * 0.5:.1f}" y="{ty:.1f}" width="{bw}" height="38" rx="12" '
                    f'fill="rgba(15,23,42,0.9)" stroke="url(#card-border)" stroke-width="1.8"/>'
                )
                parts.append(
                    f'<text x="{tx - bw * 0.5 + 24:.1f}" y="{ty + 24:.1f}" fill="#F8FAFC" '
                    f'font-family="Microsoft YaHei UI, sans-serif" font-size="16" font-weight="bold">{label}</text>'
                )
        parts.append("</svg>")
        return "\n".join(parts)

    def render_composite_png(
        self,
        bg_image_or_bytes: Any,
        out_path: str,
        anim_progress: float = 1.0,
    ) -> str:
        """用与桌面完全一致的 QPainter 渲染逻辑把矢量批注合成到背景图并保存 PNG（供验收）。"""
        if isinstance(bg_image_or_bytes, (bytes, bytearray)):
            qimg = QImage.fromData(bytes(bg_image_or_bytes))
        elif isinstance(bg_image_or_bytes, str):
            qimg = QImage(bg_image_or_bytes)
        else:
            buf = io.BytesIO()
            bg_image_or_bytes.save(buf, format="PNG")
            qimg = QImage.fromData(buf.getvalue())

        qimg = qimg.convertToFormat(QImage.Format_ARGB32)
        painter = QPainter(qimg)
        paint_annotations(
            painter,
            self._items,
            float(qimg.width()),
            float(qimg.height()),
            override_progress=anim_progress,
        )
        painter.end()
        qimg.save(out_path, "PNG")
        return out_path
