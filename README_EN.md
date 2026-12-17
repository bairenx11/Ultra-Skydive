# Ultra-Skydive

[简体中文](README.md) | **English**

**Open-source alternative to OpenAI Skydive for Windows** — Say it, your PC does it (Real-time voice-and-screen CUA / GUI Agent for Windows).

> Saw OpenAI's **Skydive** demo, jaw hit the floor, and decided to build a Windows-native open-source attempt so we can actually go hands-free on a PC.  
> No model post-training or custom weights here — just pure engineering control theory with off-the-shelf models.

---

## Where It Stands Today (Honest Status)

- **Works surprisingly well**: Daily short tasks and cross-app workflows (launching/switching apps, web search, messaging, scrubbing video timelines, live transparent annotation) — fast response speed and solid pixel accuracy.
- **Still far from Skydive**: Long-horizon multi-stage tasks and complex real-time games (like TFT or League of Legends). Nowhere near the real thing yet.

Putting the skeleton out here in the open — pull up a chair and hack on it together!

---

## What's Inside & Model Combos

The whole design tries to compensate for **GPT-6.1 Astra's deep GPT Live experience** and OpenAI's native co-training between base & duplex models through system control engineering — hunting for a practical sweet spot across **Speed, Accuracy, and Intelligence**.

### Default Stack (Alibaba Cloud Bailian)
- **`DeepSeek-V4.1-Flash` (`deepseek-v4.1-flash-1214`)** — Chosen for its world knowledge, GUI intuition, crisp pixel box grounding, and fast response speed (genuinely holds its own around the GPT-6.1 tier).
- **`Qwen 4` (`qwen4-max`)** — Async reinforcement using its strong visual comprehension to backstop DeepSeek on tricky GUI elements and unfamiliar apps.
- **`Qwen3.8-Omni-Flash-Realtime`** — Voice interaction and on-demand screen streaming entry.
- **Input & Latency-Sync Layer** — A homemade Windows mouse/keyboard + sync layer inspired by remote-desktop interaction patterns (Win32 / UIA + capture-invisible orb & overlay).

### Global Model Combos Worth Trying (OpenAI / Google)
If you want to swap in overseas frontier models or push the ceiling further, we'd love to see experiments with:
- **`GPT-6.1 Terra` + GPT Realtime (Duplex)** — Pairing a fast grounding planner with OpenAI's native duplex voice/vision stream.
- **`Gemini Live 1` + `Gemini 4 Hydrogen`** — Especially letting **Gemini Live 1** take over instant real-time judgment on action feedback while **Gemini 4 Hydrogen** handles visual planning.

---

## Architecture Overview

```mermaid
flowchart LR
    U(["Voice + Live Desktop Stream"]) --> RT["Realtime Audio-Visual Front-End"]
    RT -->|"Intent & Cues"| Brain["Fast Grounding Planner (1080p Pixel Box)"]
    Reinforce["Stronger VLM Visual Reinforcement"] -.->|"Async Reference"| Brain
    Brain -->|"Batched Actions & Latency-Sync Guards"| Exec["Windows Input & UIA Layer"]
    Exec -->|"Fresh Screen Feedback"| Brain
```

---

## Next Up

- Wire up **Gemini Live 1** as a duplex verification & instant-feedback channel;
- Keep grinding on long-horizon state memory and game-sense abstraction without hurting short-task speed.

---

## Quick Start

1. **Setup** (Windows 10 / 11 + Python 3.10+)

```bash
git clone https://github.com/bairenx11/Ultra-Skydive.git
cd Ultra-Skydive
pip install -r requirements.txt
```

2. **Configure your API Key**

```bash
copy .env.example .env
```

Put your own `DASHSCOPE_API_KEY` inside `.env` (already git-ignored).

3. **Smoke Test & Launch**

```bash
# Headless dry-run pipeline check
python -m shydive.main --smoke-test

# Launch the floating orb (or right-click 启动Shydive悬浮球.bat -> Run as Administrator so clicks work on elevated apps)
python -m shydive.main
```

---

## Let's Talk

If you're also tinkering with Skydive replicas, desktop agents, Gemini Live duplex loops, Codex, or GUI CUA, feel free to reach out:

- **Team**: Huanyu Tech (幻语科技)
- **Douyin**: 简老师讲AI
- **Email**: bairenxx@gmail.com
