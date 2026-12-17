# -*- coding: utf-8 -*-
"""Windows 用户态底层键鼠注入模块：参考网易 UU 远程 SendInput 实现路径。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import time
from typing import Callable, Iterable, Optional, Tuple

from .screen_capture import enable_dpi_awareness

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
kernel32.GlobalFree.restype = wintypes.HGLOBAL
user32.OpenClipboard.argtypes = (wintypes.HWND,)
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = ()
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = ()
user32.EmptyClipboard.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = (wintypes.UINT,)
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
user32.SetClipboardData.restype = wintypes.HANDLE


def _open_clipboard_retry(retries: int = 3) -> bool:
    for _ in range(max(1, retries)):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


def _get_clipboard_text() -> Optional[str]:
    """线程安全读取 Windows Unicode 剪贴板文本；非文本或打开失败返回 None。"""
    if not _open_clipboard_retry():
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return None
    finally:
        user32.CloseClipboard()


def _set_clipboard_text(text: str) -> bool:
    """线程安全写入 Windows Unicode 剪贴板文本。"""
    if not _open_clipboard_retry():
        return False
    h_mem = None
    try:
        if not user32.EmptyClipboard():
            return False
        raw = (text + "\0").encode("utf-16-le")
        h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
        if not h_mem:
            return False
        ptr = kernel32.GlobalLock(h_mem)
        if not ptr:
            kernel32.GlobalFree(h_mem)
            return False
        ctypes.memmove(ptr, raw, len(raw))
        kernel32.GlobalUnlock(h_mem)
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            kernel32.GlobalFree(h_mem)
            return False
        h_mem = None  # 所有权已移交系统剪贴板
        return True
    except Exception:
        if h_mem:
            kernel32.GlobalFree(h_mem)
        return False
    finally:
        user32.CloseClipboard()

# SendInput 常量
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT


VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "back": 0x08,
    "tab": 0x09,
    "return": 0x0D,
    "enter": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "ctrl_l": 0xA2,
    "alt": 0x12,
    "menu": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "caps_lock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "page_up": 0x21,
    "prior": 0x21,
    "pagedown": 0x22,
    "page_down": 0x22,
    "next": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "super": 0x5B,
    "super_l": 0x5B,
    "command": 0x5B,
    "rwin": 0x5C,
    "apps": 0x5D,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "minus": 0xBD,
    "equal": 0xBB,
    "comma": 0xBC,
    "period": 0xBE,
    "slash": 0xBF,
    "semicolon": 0xBA,
    "apostrophe": 0xDE,
    "bracketleft": 0xDB,
    "bracketright": 0xDD,
    "backslash": 0xDC,
    "grave": 0xC0,
    "volume_mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "media_next": 0xB0,
    "media_prev": 0xB1,
    "media_play_pause": 0xB3,
}

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB3}


class InputInjector:
    """基于 Win32 SendInput 的绝对坐标鼠标与 Unicode/VK 键盘注入器。"""

    def __init__(self, on_visual_click: Optional[Callable[[int, int], None]] = None) -> None:
        enable_dpi_awareness()
        self._on_visual_click = on_visual_click

    @staticmethod
    def _send(inputs: list[INPUT]) -> int:
        if not inputs:
            return 0
        arr = (INPUT * len(inputs))(*inputs)
        return int(user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))

    @staticmethod
    def _to_abs_virtual_coords(x: int, y: int) -> Tuple[int, int]:
        vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
        vw = max(1, int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)))
        vh = max(1, int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)))
        clamped_x = max(vx, min(vx + vw - 1, int(x)))
        clamped_y = max(vy, min(vy + vh - 1, int(y)))
        abs_x = int(((clamped_x - vx) * 65535) / max(1, vw - 1)) if vw > 1 else 0
        abs_y = int(((clamped_y - vy) * 65535) / max(1, vh - 1)) if vh > 1 else 0
        return abs_x, abs_y

    @staticmethod
    def get_cursor_pos() -> Tuple[int, int]:
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)

    def move_to(self, x: int, y: int, duration_ms: int = 0) -> None:
        if duration_ms > 0:
            sx, sy = self.get_cursor_pos()
            dx, dy = int(x) - sx, int(y) - sy
            if (dx * dx + dy * dy) > 144:  # 距离 > 12px 才做 80ms 轻度丝滑滑行
                steps = max(4, min(10, int(duration_ms // 12)))
                step_sleep = max(0.005, (duration_ms / 1000.0) / steps)
                for i in range(1, steps):
                    u = i / float(steps)
                    ease = 1.0 - (1.0 - u) ** 3
                    ix = int(round(sx + dx * ease))
                    iy = int(round(sy + dy * ease))
                    ax, ay = self._to_abs_virtual_coords(ix, iy)
                    inp = INPUT(type=INPUT_MOUSE)
                    inp.union.mi = MOUSEINPUT(
                        dx=ax,
                        dy=ay,
                        mouseData=0,
                        dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                        time=0,
                        dwExtraInfo=0,
                    )
                    self._send([inp])
                    time.sleep(step_sleep)
        ax, ay = self._to_abs_virtual_coords(x, y)
        inp = INPUT(type=INPUT_MOUSE)
        inp.union.mi = MOUSEINPUT(
            dx=ax,
            dy=ay,
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=0,
        )
        self._send([inp])

    def _mouse_flag(self, flags: int, mouse_data: int = 0) -> None:
        inp = INPUT(type=INPUT_MOUSE)
        inp.union.mi = MOUSEINPUT(dx=0, dy=0, mouseData=mouse_data, dwFlags=flags, time=0, dwExtraInfo=0)
        self._send([inp])

    def _notify_click(self, x: Optional[int], y: Optional[int]) -> None:
        if self._on_visual_click is not None:
            if x is None or y is None:
                cx, cy = self.get_cursor_pos()
            else:
                cx, cy = int(x), int(y)
            try:
                self._on_visual_click(cx, cy)
            except Exception:
                pass

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        count: int = 1,
        smooth_ms: int = 0,
    ) -> None:
        if x is not None and y is not None:
            self.move_to(x, y, duration_ms=smooth_ms)
            time.sleep(0.03)
        self._notify_click(x, y)
        btn_map = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }
        down_flag, up_flag = btn_map.get(button, btn_map["left"])
        for idx in range(max(1, count)):
            self._mouse_flag(down_flag)
            time.sleep(0.02)
            self._mouse_flag(up_flag)
            if idx + 1 < count:
                time.sleep(0.06)

    def long_press(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        duration_ms: int = 800,
        button: str = "left",
        smooth_ms: int = 0,
    ) -> None:
        """移动至目标点并长按指定毫秒后释放。"""
        if x is not None and y is not None:
            self.move_to(x, y, duration_ms=smooth_ms)
            time.sleep(0.03)
        self._notify_click(x, y)
        btn_map = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        }
        down_flag, up_flag = btn_map.get(button, btn_map["left"])
        hold_sec = max(0.15, min(5.0, float(duration_ms) / 1000.0))
        self._mouse_flag(down_flag)
        time.sleep(hold_sec)
        self._mouse_flag(up_flag)

    def drag_to(
        self,
        end_x: int,
        end_y: int,
        start_x: Optional[int] = None,
        start_y: Optional[int] = None,
        steps: int = 18,
        pre_down_ms: int = 60,
        hold_down_ms: int = 110,
        move_ms: int = 220,
        pre_up_ms: int = 90,
        post_up_ms: int = 40,
    ) -> None:
        if start_x is not None and start_y is not None:
            self.move_to(start_x, start_y, duration_ms=40)
            time.sleep(max(0.02, pre_down_ms / 1000.0))
            sx, sy = int(start_x), int(start_y)
        else:
            sx, sy = self.get_cursor_pos()
        self._notify_click(end_x, end_y)
        self._mouse_flag(MOUSEEVENTF_LEFTDOWN)
        # 3D/DirectX 引擎下按下后必须蓄力停顿，防止引擎把抓起吞成单击或丢抓
        time.sleep(max(0.04, hold_down_ms / 1000.0))
        n_steps = max(6, int(steps))
        step_sleep = max(0.008, (move_ms / 1000.0) / n_steps)
        for i in range(1, n_steps + 1):
            t = i / float(n_steps)
            ease = 1.0 - (1.0 - t) ** 2
            nx = int(round(sx + (end_x - sx) * ease))
            ny = int(round(sy + (end_y - sy) * ease))
            self.move_to(nx, ny)
            time.sleep(step_sleep)
        # 到达终点后停顿等待目标槽位/出售区激活高亮再释放左键
        time.sleep(max(0.03, pre_up_ms / 1000.0))
        self._mouse_flag(MOUSEEVENTF_LEFTUP)
        if post_up_ms > 0:
            time.sleep(post_up_ms / 1000.0)

    def scroll(
        self,
        pixels: int,
        horizontal: bool = False,
        x: Optional[int] = None,
        y: Optional[int] = None,
    ) -> None:
        if x is not None and y is not None:
            self.move_to(x, y)
            time.sleep(0.02)
        # 约定：正数向下/向右或模型常见 +/-，若 abs(pixels) 较小则按刻度处理，否则按像素近似换算
        delta_units = int(pixels) if abs(pixels) >= 60 else int(pixels) * WHEEL_DELTA
        if abs(pixels) < 60 and pixels != 0:
            # gui-plus scroll pixels 常传如 -5 / 5 或 -300 / 300
            delta_units = int(pixels) * WHEEL_DELTA
        flag = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
        # DWORD 接收无符号 32 位补码
        self._mouse_flag(flag, mouse_data=ctypes.c_uint32(delta_units).value)

    def _resolve_vk(self, key_name: str) -> Optional[int]:
        raw = str(key_name).strip()
        if not raw:
            return None
        low = raw.lower().replace("-", "_").replace(" ", "")
        if low in VK_MAP:
            return VK_MAP[low]
        if len(raw) == 1:
            ch = raw.upper()
            if "A" <= ch <= "Z" or "0" <= ch <= "9":
                return ord(ch)
            vk = user32.VkKeyScanW(ord(raw))
            if vk != -1:
                return vk & 0xFF
        return None

    def _key_vk_event(self, vk: int, is_up: bool) -> None:
        scan = user32.MapVirtualKeyW(vk, 0)
        flags = KEYEVENTF_KEYUP if is_up else 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.union.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
        self._send([inp])

    def press_keys(self, keys: Iterable[str] | str) -> None:
        if isinstance(keys, str):
            # 支持 "ctrl+c" 或 "Return"
            parts = [p.strip() for p in keys.split("+") if p.strip()] if "+" in keys else [keys.strip()]
        else:
            parts = [str(k).strip() for k in keys if str(k).strip()]
        vks = [vk for vk in (self._resolve_vk(p) for p in parts) if vk is not None]
        if not vks:
            return
        for vk in vks:
            self._key_vk_event(vk, is_up=False)
            time.sleep(0.015)
        for vk in reversed(vks):
            self._key_vk_event(vk, is_up=True)
            time.sleep(0.015)

    def adjust_volume(self, direction: str = "up", steps: int = 5) -> None:
        """通过 Win32 硬件多媒体虚拟键直接调节系统音量（零弹窗、零误点静音）。"""
        d = (direction or "up").strip().lower()
        if d == "mute":
            self.press_keys(["volume_mute"])
            return
        vk_name = "volume_up" if d in ("up", "raise", "louder", "+") else "volume_down"
        count = max(1, min(25, int(steps or 5)))
        for _ in range(count):
            self.press_keys([vk_name])
            time.sleep(0.015)

    def set_volume_percent(self, level: int) -> None:
        """1 步精准设置 Windows 系统音量百分比（0..100）：极速归零后精确步进，总耗时 <0.25s。"""
        target = max(0, min(100, int(level)))
        vk_down = VK_MAP["volume_down"]
        vk_up = VK_MAP["volume_up"]
        for _ in range(50):
            self._key_vk_event(vk_down, is_up=False)
            self._key_vk_event(vk_down, is_up=True)
            time.sleep(0.002)
        up_steps = int(round(target / 2.0))
        for _ in range(up_steps):
            self._key_vk_event(vk_up, is_up=False)
            self._key_vk_event(vk_up, is_up=True)
            time.sleep(0.002)

    def type_text(self, text: str, prefer_clipboard: bool = True, clear_first: bool = False) -> str:
        """优先安全剪贴板粘贴（完整保留原剪贴板），失败时自动降级到降速 KEYEVENTF_UNICODE。"""
        if clear_first:
            self.press_keys(["ctrl", "a"])
            time.sleep(0.03)
            self.press_keys(["backspace"])
            time.sleep(0.05)

        if not text:
            return "empty"

        trailing_enter = text.endswith("\n")
        body = text[:-1] if trailing_enter else text

        if prefer_clipboard and body:
            prev_clip = _get_clipboard_text()
            if _set_clipboard_text(body):
                time.sleep(0.03)
                self.press_keys(["ctrl", "v"])
                time.sleep(0.08)
                if prev_clip is not None:
                    _set_clipboard_text(prev_clip)
                if trailing_enter:
                    time.sleep(0.03)
                    self.press_keys(["enter"])
                return "clipboard"

        for ch in text:
            if ch == "\n":
                self.press_keys(["enter"])
                continue
            if ch == "\t":
                self.press_keys(["tab"])
                continue
            code = ord(ch)
            down = INPUT(type=INPUT_KEYBOARD)
            down.union.ki = KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)
            up = INPUT(type=INPUT_KEYBOARD)
            up.union.ki = KEYBDINPUT(
                wVk=0,
                wScan=code,
                dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                time=0,
                dwExtraInfo=0,
            )
            self._send([down, up])
            time.sleep(0.012)
        return "unicode"
