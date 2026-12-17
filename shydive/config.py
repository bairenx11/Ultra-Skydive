# -*- coding: utf-8 -*-
"""Shydive（OpenAI Skydive 工程复刻）配置加载模块。"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"

load_dotenv(ENV_PATH, override=False)


@dataclass(frozen=True)
class SkydiveConfig:
    """运行期配置集合。"""

    api_key: str
    realtime_ws_url: str = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen3.8-omni-flash-realtime"
    realtime_voice: str = "Tina"
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    planner_model: str = "deepseek-v4.1-flash-1214"
    strategist_model: str = "qwen4-max"
    staff_model: str = "qwen4-max"
    use_round_strategist: bool = True
    planner_coord_mode: str = "pixel"  # "pixel"（按发送截图实际像素坐标输出）或 "norm"（0..1000归一化）
    use_coach_agent: bool = False  # 关闭教练思考模型，极简高速单脑直驱
    planner_width: int = 1920
    planner_jpeg_quality: int = 82
    reaction_width: int = 512
    reaction_jpeg_quality: int = 68
    planner_timeout_sec: float = 20.0
    use_planner_brain: bool = True

    gui_native_url: str = "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
    gui_model: str = "gui-plus-2026-02-26"

    # 自适应音视频流参数（640x360 Q=65 单帧 Base64 <120KB，远低于 Realtime 256KB 限制）
    realtime_video_stream: bool = True  # Netcode 帧差/说话双重门控的 Realtime 按需视频推流开关
    stream_width: int = 640
    stream_jpeg_quality: int = 62
    stream_fps: float = 1.0
    stream_active_fps: float = 1.0
    stream_idle_keepalive_sec: float = 5.0
    stream_keepalive_sec: float = 5.0
    stream_change_mad_threshold: float = 12.0  # 过滤唱片旋转与战斗小特效，仅大跨度切屏/显著弹窗推帧
    stream_max_frames_per_session: int = 45  # 单会话推满 N 帧后于空闲期无感重连，防上下文膨胀

    # GUI-Plus 兜底高清定位参数与目标驱动链路参数
    gui_width: int = 1600
    gui_jpeg_quality: int = 88
    gui_timeout_sec: float = 20.0
    gui_max_steps_default: int = 10
    gui_max_steps_hard_limit: int = 80
    gui_post_action_wait_sec: float = 0.35

    # 音频参数（与 qwen3.8-omni-flash-realtime 严格对齐）
    input_sample_rate: int = 16000
    output_sample_rate: int = 24000
    audio_channels: int = 1
    audio_sample_bits: int = 16
    echo_guard_default: bool = True


def load_config() -> SkydiveConfig:
    """读取 .env 并校验 DASHSCOPE_API_KEY。"""
    load_dotenv(ENV_PATH, override=False)
    api_key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(f"未在 {ENV_PATH} 或环境变量中找到 DASHSCOPE_API_KEY")
    planner_model = os.getenv("SKYDIVE_PLANNER_MODEL", "deepseek-v4.1-flash-1214").strip() or "deepseek-v4.1-flash-1214"
    strategist_model = os.getenv("SKYDIVE_STRATEGIST_MODEL", "qwen4-max").strip() or "qwen4-max"
    staff_model = os.getenv("SKYDIVE_STAFF_MODEL", "qwen4-max").strip() or "qwen4-max"
    use_round_strategist = os.getenv("SKYDIVE_USE_STRATEGIST", "1").strip().lower() in ("1", "true", "yes")
    default_coord_mode = "pixel" if "deepseek" in planner_model.lower() else "norm"
    coord_mode = os.getenv("SKYDIVE_COORD_MODE", default_coord_mode).strip().lower() or default_coord_mode
    use_coach = os.getenv("SKYDIVE_USE_COACH", "0").strip().lower() in ("1", "true", "yes")
    realtime_video_stream = os.getenv("SKYDIVE_REALTIME_VIDEO_STREAM", "1").strip().lower() in ("1", "true", "yes")
    return SkydiveConfig(
        api_key=api_key,
        dashscope_base_url=os.getenv(
            "DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
        ).strip()
        or "https://dashscope.aliyuncs.com/compatible-mode/v1",
        planner_model=planner_model,
        strategist_model=strategist_model,
        staff_model=staff_model,
        use_round_strategist=use_round_strategist,
        planner_coord_mode=coord_mode,
        use_coach_agent=use_coach,
        realtime_video_stream=realtime_video_stream,
    )
