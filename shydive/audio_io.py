# -*- coding: utf-8 -*-
"""基于 PyQt5.QtMultimedia 的 16kHz 麦克风采集与 24kHz 扬声器流式播放模块。"""

from __future__ import annotations

from collections import deque
import struct
import threading
import time
from typing import Callable, Optional

from PyQt5.QtCore import QIODevice, QObject, pyqtSignal
from PyQt5.QtMultimedia import QAudio, QAudioDeviceInfo, QAudioFormat, QAudioInput, QAudioOutput


def make_pcm_format(sample_rate: int, channels: int = 1, sample_bits: int = 16) -> QAudioFormat:
    """构造 Little-Endian SignedInt PCM 格式。"""
    fmt = QAudioFormat()
    fmt.setSampleRate(sample_rate)
    fmt.setChannelCount(channels)
    fmt.setSampleSize(sample_bits)
    fmt.setCodec("audio/pcm")
    fmt.setByteOrder(QAudioFormat.LittleEndian)
    fmt.setSampleType(QAudioFormat.SignedInt)
    return fmt


class _SpeakerBufferDevice(QIODevice):
    """线程安全的 24kHz PCM 播放环形缓冲设备，由 Qt 音频拉流回调读取。"""

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._last_nonempty_ts: float = 0.0

    def enqueue(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        with self._lock:
            self._buf.extend(pcm_bytes)
            # 保护上限约 15 秒缓冲，防止异常堆积
            max_bytes = 24000 * 2 * 15
            if len(self._buf) > max_bytes:
                del self._buf[: len(self._buf) - max_bytes]
            self._last_nonempty_ts = time.monotonic()

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()

    def is_playing_recently(self, tail_guard_sec: float = 0.35) -> bool:
        with self._lock:
            if len(self._buf) > 0:
                return True
        return (time.monotonic() - self._last_nonempty_ts) < tail_guard_sec

    def readData(self, maxlen: int) -> bytes:
        if maxlen <= 0:
            return b""
        with self._lock:
            if not self._buf:
                # 连续补零静音保持设备稳定不卡顿
                return b"\x00" * maxlen
            take = min(maxlen, len(self._buf))
            chunk = bytes(self._buf[:take])
            del self._buf[:take]
            if take < maxlen:
                chunk += b"\x00" * (maxlen - take)
            return chunk

    def writeData(self, data: bytes) -> int:
        return 0

    def bytesAvailable(self) -> int:
        return 4800 + super().bytesAvailable()

    def isSequential(self) -> bool:
        return True


class AudioIOEngine(QObject):
    """统一管理 16kHz 采集与 24kHz 播放，带防回声门控。"""

    audio_error = pyqtSignal(str)
    mic_level = pyqtSignal(float)

    def __init__(
        self,
        input_rate: int = 16000,
        output_rate: int = 24000,
        echo_guard: bool = True,
        on_mic_pcm: Optional[Callable[[bytes], None]] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._input_rate = input_rate
        self._output_rate = output_rate
        self._echo_guard = echo_guard
        self._on_mic_pcm = on_mic_pcm

        self._audio_in: Optional[QAudioInput] = None
        self._in_io: Optional[QIODevice] = None
        self._audio_out: Optional[QAudioOutput] = None
        self._out_dev: Optional[_SpeakerBufferDevice] = None
        self._started = False
        self._mic_muted = False
        self._recent_rms = deque(maxlen=5)

    def set_echo_guard(self, enabled: bool) -> None:
        self._echo_guard = bool(enabled)

    def set_mic_muted(self, muted: bool) -> None:
        self._mic_muted = bool(muted)

    def is_echo_guard_active(self) -> bool:
        return self._echo_guard

    def start(self) -> None:
        if self._started:
            return
        # 初始化输出设备（24kHz PCM）
        out_fmt = make_pcm_format(self._output_rate)
        out_dev_info = QAudioDeviceInfo.defaultOutputDevice()
        if out_dev_info.isNull():
            raise RuntimeError("未检测到可用音频输出设备（扬声器/耳机）")
        if not out_dev_info.isFormatSupported(out_fmt):
            out_fmt = out_dev_info.nearestFormat(out_fmt)

        self._out_dev = _SpeakerBufferDevice(self)
        self._out_dev.open(QIODevice.ReadOnly)
        self._audio_out = QAudioOutput(out_dev_info, out_fmt, self)
        self._audio_out.setBufferSize(9600)
        self._audio_out.start(self._out_dev)

        # 初始化输入设备（16kHz PCM）
        in_fmt = make_pcm_format(self._input_rate)
        in_dev_info = QAudioDeviceInfo.defaultInputDevice()
        if in_dev_info.isNull():
            self.audio_error.emit("未检测到麦克风，仅支持文字输入对话")
        else:
            if not in_dev_info.isFormatSupported(in_fmt):
                in_fmt = in_dev_info.nearestFormat(in_fmt)
            self._audio_in = QAudioInput(in_dev_info, in_fmt, self)
            self._audio_in.setBufferSize(6400)
            self._in_io = self._audio_in.start()
            if self._in_io is not None:
                self._in_io.readyRead.connect(self._handle_mic_ready)
        self._started = True

    def stop(self) -> None:
        self._started = False
        if self._in_io is not None:
            try:
                self._in_io.readyRead.disconnect(self._handle_mic_ready)
            except Exception:
                pass
            self._in_io = None
        if self._audio_in is not None:
            self._audio_in.stop()
            self._audio_in.deleteLater()
            self._audio_in = None
        if self._audio_out is not None:
            self._audio_out.stop()
            self._audio_out.deleteLater()
            self._audio_out = None
        if self._out_dev is not None:
            self._out_dev.clear()
            self._out_dev.close()
            self._out_dev.deleteLater()
            self._out_dev = None

    def play_pcm24(self, pcm_bytes: bytes) -> None:
        if self._out_dev is not None and pcm_bytes:
            self._out_dev.enqueue(pcm_bytes)

    def clear_playback(self) -> None:
        if self._out_dev is not None:
            self._out_dev.clear()

    def _handle_mic_ready(self) -> None:
        if not self._started or self._in_io is None or self._on_mic_pcm is None:
            return
        data = bytes(self._in_io.readAll())
        if not data:
            return
        try:
            n_samples = len(data) // 2
            if n_samples > 0:
                samples = struct.unpack(f"<{n_samples}h", data[: n_samples * 2])
                rms = int((sum(s * s for s in samples) / n_samples) ** 0.5)
            else:
                rms = 0
        except Exception:
            rms = 0
        level = min(1.0, rms / 6000.0)
        self.mic_level.emit(level)

        if self._mic_muted:
            return

        # 防回声门控：AI 正在外放说话时，将采集音频置为静音防止自我触发 VAD
        if self._echo_guard and self._out_dev is not None and self._out_dev.is_playing_recently():
            self._on_mic_pcm(b"\x00" * len(data))
            return

        self._on_mic_pcm(data)
