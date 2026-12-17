# -*- coding: utf-8 -*-
"""桌面低延迟采集模块：优先使用 DXGI Desktop Duplication (dxcam)，无缝回退 mss.MSS()。"""

from __future__ import annotations

import base64
import ctypes
from dataclasses import dataclass
import io
import threading
import time
from typing import Optional, Sequence

import mss
import numpy as np
from PIL import Image, ImageDraw


def draw_click_marker(jpeg_bytes: bytes, norm_coord: Sequence[float], step_num: int = 1) -> str:
    """在截图上绘制上一步落点的亮黄色十字圆圈标注，返回 base64 JPEG 供 GUI 模型自省纠偏。"""
    img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    w, h = img.size
    nx = max(0.0, min(1000.0, float(norm_coord[0])))
    ny = max(0.0, min(1000.0, float(norm_coord[1])))
    mx = int(round((nx / 1000.0) * max(1, w - 1)))
    my = int(round((ny / 1000.0) * max(1, h - 1)))

    draw = ImageDraw.Draw(img)
    r = 20
    arm = 28
    yellow = (255, 230, 0)
    outline_dark = (20, 20, 20)
    # 先画细黑外描边再画亮黄十字圈，保证在浅色/深色背景都清晰醒目
    draw.ellipse([mx - r - 1, my - r - 1, mx + r + 1, my + r + 1], outline=outline_dark, width=6)
    draw.ellipse([mx - r, my - r, mx + r, my + r], outline=yellow, width=4)
    draw.line([mx - arm, my, mx + arm, my], fill=yellow, width=3)
    draw.line([mx, my - arm, mx, my + arm], fill=yellow, width=3)
    draw.rectangle([mx + 14, my - 24, mx + 44, my - 6], fill=yellow)
    draw.text((mx + 17, my - 22), f"#{step_num}", fill=(0, 0, 0))

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def draw_cursor_indicator(
    jpeg_bytes: bytes,
    norm_coord: Sequence[float],
    last_action_px: Optional[Sequence[float]] = None,
    last_action_end_px: Optional[Sequence[float]] = None,
) -> str:
    """在内存截图副本上叠加亮青光标箭头；若提供上步落点则叠加红白十字准星以辅助视觉微调校准。"""
    img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    w, h = img.size
    nx = max(0.0, min(1000.0, float(norm_coord[0])))
    ny = max(0.0, min(1000.0, float(norm_coord[1])))
    mx = int(round((nx / 1000.0) * max(1, w - 1)))
    my = int(round((ny / 1000.0) * max(1, h - 1)))

    draw = ImageDraw.Draw(img)

    # 先画上步真实落点红白黄金中号准星（在 366-token 低清编码下仍清晰辨认偏移方向）
    if last_action_px is not None and len(last_action_px) >= 2:
        lx = max(0, min(w - 1, int(round(float(last_action_px[0])))))
        ly = max(0, min(h - 1, int(round(float(last_action_px[1])))))
        if last_action_end_px is not None and len(last_action_end_px) >= 2:
            ex = max(0, min(w - 1, int(round(float(last_action_end_px[0])))))
            ey = max(0, min(h - 1, int(round(float(last_action_end_px[1])))))
            draw.line((lx, ly, ex, ey), fill=(255, 255, 255), width=4)
            draw.line((lx, ly, ex, ey), fill=(239, 36, 36), width=2)
            draw.ellipse([ex - 7, ey - 7, ex + 7, ey + 7], outline=(255, 255, 255), width=2)
            draw.ellipse([ex - 6, ey - 6, ex + 6, ey + 6], outline=(249, 115, 22), width=2)
        draw.ellipse([lx - 11, ly - 11, lx + 11, ly + 11], outline=(255, 255, 255), width=3)
        draw.ellipse([lx - 10, ly - 10, lx + 10, ly + 10], outline=(239, 36, 36), width=2)
        draw.line((lx - 14, ly, lx + 14, ly), fill=(239, 36, 36), width=2)
        draw.line((lx, ly - 14, lx, ly + 14), fill=(239, 36, 36), width=2)
        draw.ellipse([lx - 2, ly - 2, lx + 2, ly + 2], fill=(239, 36, 36))

    r = 8
    draw.ellipse([mx - r - 1, my - r - 1, mx + r + 1, my + r + 1], outline=(15, 23, 42), width=2)
    draw.ellipse([mx - r, my - r, mx + r, my + r], outline=(56, 189, 248), width=2)

    arrow_poly = [
        (mx, my),
        (mx, my + 17),
        (mx + 4, my + 13),
        (mx + 8, my + 19),
        (mx + 10, my + 17),
        (mx + 7, my + 11),
        (mx + 13, my + 11),
    ]
    draw.polygon(arrow_poly, fill=(255, 255, 255), outline=(15, 23, 42))

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def compute_frame_diff(
    before_jpeg: bytes,
    after_jpeg: bytes,
    norm_coord: Optional[Sequence[float]] = None,
) -> dict[str, float]:
    """计算全局 MAD、80x54 局部 MAD 及原图分辨率 64x64 Micro-ROI 像素翻转（捕捉暂停/勾选等小按钮状态切换）。"""
    orig_b = Image.open(io.BytesIO(before_jpeg)).convert("L")
    orig_a = Image.open(io.BytesIO(after_jpeg)).convert("L")
    if orig_a.size != orig_b.size:
        orig_a = orig_a.resize(orig_b.size, Image.Resampling.BILINEAR)

    w, h = 320, 180
    img_b = orig_b.resize((w, h), Image.Resampling.BILINEAR)
    img_a = orig_a.resize((w, h), Image.Resampling.BILINEAR)
    arr_b = np.asarray(img_b, dtype=np.int16)
    arr_a = np.asarray(img_a, dtype=np.int16)
    diff = np.abs(arr_a - arr_b)
    global_mad = float(np.mean(diff))

    local_mad = global_mad
    micro_mad = global_mad
    micro_changed_ratio = 0.0
    if norm_coord is not None and len(norm_coord) >= 2:
        nx = max(0.0, min(1000.0, float(norm_coord[0])))
        ny = max(0.0, min(1000.0, float(norm_coord[1])))
        cx = int(round((nx / 1000.0) * (w - 1)))
        cy = int(round((ny / 1000.0) * (h - 1)))
        half_w, half_h = 40, 27  # 80x54 局部窗口（约对应原屏 480x320）
        x0 = max(0, cx - half_w)
        x1 = min(w, cx + half_w)
        y0 = max(0, cy - half_h)
        y1 = min(h, cy + half_h)
        if x1 > x0 and y1 > y0:
            local_mad = float(np.mean(diff[y0:y1, x0:x1]))

        # 原图分辨率下紧致 64x64 Micro-ROI：专治小图标翻转（如 || -> ▶）在 320x180 下被稀释的问题
        ow, oh = orig_b.size
        ox = int(round((nx / 1000.0) * max(1, ow - 1)))
        oy = int(round((ny / 1000.0) * max(1, oh - 1)))
        mx0, mx1 = max(0, ox - 32), min(ow, ox + 32)
        my0, my1 = max(0, oy - 32), min(oh, oy + 32)
        if mx1 > mx0 and my1 > my0:
            ob_roi = np.asarray(orig_b.crop((mx0, my0, mx1, my1)), dtype=np.int16)
            oa_roi = np.asarray(orig_a.crop((mx0, my0, mx1, my1)), dtype=np.int16)
            mdiff = np.abs(oa_roi - ob_roi)
            micro_mad = float(np.mean(mdiff))
            micro_changed_ratio = float(np.mean(mdiff >= 18))

    return {
        "global_mad": round(global_mad, 3),
        "local_mad": round(local_mad, 3),
        "micro_mad": round(micro_mad, 3),
        "micro_changed_ratio": round(micro_changed_ratio, 4),
    }


def is_frame_changed(diff_info: dict[str, float]) -> bool:
    """统一判变标准：兼顾全屏变化与原图 64x64 局部小控件翻转。"""
    return (
        float(diff_info.get("global_mad", 0.0)) >= 0.6
        or float(diff_info.get("local_mad", 0.0)) >= 1.2
        or float(diff_info.get("micro_mad", 0.0)) >= 2.2
        or float(diff_info.get("micro_changed_ratio", 0.0)) >= 0.035
    )


def enable_dpi_awareness() -> None:
    """开启 Per-Monitor DPI Awareness，确保坐标与物理像素严格 1:1。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


@dataclass
class MonitorRect:
    """主显示器物理区域。"""

    left: int
    top: int
    width: int
    height: int


@dataclass
class CaptureFrame:
    """编码后的截屏帧结果。"""

    jpeg_bytes: bytes
    jpeg_b64: str
    width: int
    height: int
    monitor: MonitorRect
    backend: str


def draw_visual_hint_box(
    jpeg_bytes: bytes,
    norm_bbox: list[float],
    color: tuple[int, int, int] = (239, 68, 68),
    width: int = 3,
) -> str:
    """在全图上叠加轻量细红框（Visual Prompting），引导 gui-plus 在不丢全图上下文的前提下精准聚焦目标区。"""
    img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    w, h = img.size
    x1 = max(0, min(w - 1, int(round(float(norm_bbox[0]) / 1000.0 * w))))
    y1 = max(0, min(h - 1, int(round(float(norm_bbox[1]) / 1000.0 * h))))
    x2 = max(0, min(w - 1, int(round(float(norm_bbox[2]) / 1000.0 * w))))
    y2 = max(0, min(h - 1, int(round(float(norm_bbox[3]) / 1000.0 * h))))
    if x2 > x1 + 4 and y2 > y1 + 4:
        draw = ImageDraw.Draw(img)
        draw.rectangle([x1, y1, x2, y2], outline=color, width=width)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=86, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


class ScreenCapturer:
    """统一封装 DXGI (dxcam) 与 MSS 的桌面帧捕获器。"""

    def __init__(self) -> None:
        enable_dpi_awareness()
        self._lock = threading.Lock()
        self._dx_camera = None
        self._backend = "mss"
        self._last_stream_thumb: Optional[np.ndarray] = None
        self._last_stream_push_ts: float = 0.0
        self._monitor = self._probe_primary_monitor()
        self._try_init_dxgi()

    def _probe_primary_monitor(self) -> MonitorRect:
        with mss.MSS() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            return MonitorRect(
                left=int(mon["left"]),
                top=int(mon["top"]),
                width=int(mon["width"]),
                height=int(mon["height"]),
            )

    def _try_init_dxgi(self) -> None:
        try:
            import dxcam  # type: ignore

            cam = dxcam.create(output_color="RGB")
            if cam is not None:
                self._dx_camera = cam
                self._backend = "dxgi-dxcam"
        except Exception:
            self._dx_camera = None
            self._backend = "mss"

    @property
    def backend(self) -> str:
        return self._backend

    @property
    def monitor(self) -> MonitorRect:
        return self._monitor

    def _grab_pil_image(self) -> Image.Image:
        """抓取当前主屏为 RGB PIL Image。"""
        with self._lock:
            if self._dx_camera is not None:
                try:
                    frame = self._dx_camera.grab()
                    if frame is not None:
                        return Image.fromarray(frame, mode="RGB")
                except Exception:
                    pass
            try:
                with mss.MSS() as sct:
                    mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                    self._monitor = MonitorRect(
                        left=int(mon["left"]),
                        top=int(mon["top"]),
                        width=int(mon["width"]),
                        height=int(mon["height"]),
                    )
                    shot = sct.grab(mon)
                    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            except Exception as exc:
                from PIL import ImageGrab

                try:
                    return ImageGrab.grab().convert("RGB")
                except Exception as grab_exc:
                    raise RuntimeError(
                        f"桌面抓屏受限（可能处于锁屏/UAC界面或无桌面会话）：{exc}"
                    ) from grab_exc

    def capture_resized_jpeg(self, target_width: int, quality: int) -> CaptureFrame:
        """抓屏并等比缩放到 target_width 编码为 JPEG。"""
        img = self._grab_pil_image()
        orig_w, orig_h = img.size
        if target_width > 0 and orig_w > target_width:
            target_h = max(1, round(orig_h * (target_width / orig_w)))
            resample = Image.Resampling.BILINEAR if target_width <= 480 else Image.Resampling.LANCZOS
            img = img.resize((target_width, target_h), resample)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        raw = buf.getvalue()
        return CaptureFrame(
            jpeg_bytes=raw,
            jpeg_b64=base64.b64encode(raw).decode("ascii"),
            width=img.width,
            height=img.height,
            monitor=self._monitor,
            backend=self._backend,
        )

    def capture_fast_luma_thumb(self, size: tuple[int, int] = (64, 36)) -> np.ndarray:
        """零编码超轻量灰度缩略图抓取（跳过 JPEG/Base64 编码），专供 25ms 高速突变检测。"""
        img = self._grab_pil_image().convert("L").resize(size, Image.Resampling.NEAREST)
        return np.asarray(img, dtype=np.int16)

    def capture_cropped_jpeg(
        self,
        bbox_norm: Sequence[float],
        pad_ratio: float = 0.08,
        max_width: int = 1280,
        quality: int = 88,
    ) -> CaptureFrame:
        """抓取原图并按 [0..1000] 粗框无损裁切局部特写，返回的 MonitorRect 可直接反算全屏物理像素。"""
        img = self._grab_pil_image()
        return crop_pil_by_norm_bbox(
            img=img,
            monitor=self._monitor,
            bbox_norm=bbox_norm,
            pad_ratio=pad_ratio,
            max_width=max_width,
            quality=quality,
            backend=self._backend,
        )


def crop_pil_by_norm_bbox(
    img: Image.Image,
    monitor: MonitorRect,
    bbox_norm: Sequence[float],
    pad_ratio: float = 0.08,
    max_width: int = 1280,
    quality: int = 88,
    backend: str = "mss",
) -> CaptureFrame:
    """Coarse-to-Fine 裁切：保留原图无损细节并保证最小裁切面积，返回的 MonitorRect 对应全屏物理偏移。"""
    orig_w, orig_h = img.size
    x1n, y1n, x2n, y2n = [max(0.0, min(1000.0, float(v))) for v in bbox_norm[:4]]
    if x1n > x2n:
        x1n, x2n = x2n, x1n
    if y1n > y2n:
        y1n, y2n = y2n, y1n

    # 确保裁切框宽高至少占原图 22%，避免局部太窄丢失上下文参照
    min_span = 220.0
    if (x2n - x1n) < min_span:
        cx = (x1n + x2n) * 0.5
        x1n = max(0.0, cx - min_span * 0.5)
        x2n = min(1000.0, x1n + min_span)
        x1n = max(0.0, x2n - min_span)
    if (y2n - y1n) < min_span:
        cy = (y1n + y2n) * 0.5
        y1n = max(0.0, cy - min_span * 0.5)
        y2n = min(1000.0, y1n + min_span)
        y1n = max(0.0, y2n - min_span)

    bw = (x2n - x1n) * (orig_w / 1000.0)
    bh = (y2n - y1n) * (orig_h / 1000.0)
    pad_x = bw * pad_ratio
    pad_y = bh * pad_ratio

    cx1 = max(0, int(round(x1n * (orig_w / 1000.0) - pad_x)))
    cy1 = max(0, int(round(y1n * (orig_h / 1000.0) - pad_y)))
    cx2 = min(orig_w, int(round(x2n * (orig_w / 1000.0) + pad_x)))
    cy2 = min(orig_h, int(round(y2n * (orig_h / 1000.0) + pad_y)))
    if cx2 <= cx1:
        cx2 = min(orig_w, cx1 + 100)
    if cy2 <= cy1:
        cy2 = min(orig_h, cy1 + 100)

    crop_w = cx2 - cx1
    crop_h = cy2 - cy1
    cropped = img.crop((cx1, cy1, cx2, cy2))
    if max_width > 0 and cropped.width > max_width:
        th = max(1, round(cropped.height * (max_width / cropped.width)))
        cropped = cropped.resize((max_width, th), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    cropped.save(buf, format="JPEG", quality=quality, optimize=True)
    raw = buf.getvalue()

    scale_x = monitor.width / max(1, orig_w)
    scale_y = monitor.height / max(1, orig_h)
    sub_monitor = MonitorRect(
        left=monitor.left + int(round(cx1 * scale_x)),
        top=monitor.top + int(round(cy1 * scale_y)),
        width=max(1, int(round(crop_w * scale_x))),
        height=max(1, int(round(crop_h * scale_y))),
    )
    return CaptureFrame(
        jpeg_bytes=raw,
        jpeg_b64=base64.b64encode(raw).decode("ascii"),
        width=cropped.width,
        height=cropped.height,
        monitor=sub_monitor,
        backend=backend,
    )

    def capture_stream_frame_if_needed(
        self,
        target_width: int = 384,
        quality: int = 45,
        keepalive_sec: float = 4.0,
        force: bool = False,
    ) -> Optional[CaptureFrame]:
        """抓取低清流帧：画面无明显变化时按 keepalive_sec 保活推帧，避免浪费带宽。"""
        frame = self.capture_resized_jpeg(target_width=target_width, quality=quality)
        now = time.monotonic()
        thumb = np.asarray(
            Image.open(io.BytesIO(frame.jpeg_bytes)).resize((48, 27)).convert("L"),
            dtype=np.int16,
        )
        changed = True
        if self._last_stream_thumb is not None:
            mad = float(np.mean(np.abs(thumb - self._last_stream_thumb)))
            changed = mad >= 1.2
        if force or changed or (now - self._last_stream_push_ts >= keepalive_sec):
            self._last_stream_thumb = thumb
            self._last_stream_push_ts = now
            return frame
        return None
