# Ultra-Skydive

**简体中文** | [English](README_EN.md)

**Open-source alternative to OpenAI Skydive for Windows** — 纯语音实时桌面操控 Agent（Windows 原生可用 · CUA / GUI Agent）

> 看完 GPT 的 **Skydive** 演示直接震惊瘫坐，实在手痒想复刻一个能真正摆脱双手操控电脑的小东西。  
> 条件有限就不去魔改模型层了，纯粹从**工程控制论**的角度出发，手里有什么现成模型就用什么模型。

---

## 目前进度

- **已实现**：日常短任务、跨软件操作（开软件、切窗口、网页搜索、发消息、拖进度条等），目前响应速度和定位准确度都还挺不错。
- **不足之处**：长周期多阶段任务，以及《云顶之弈》《英雄联盟》这类复杂实时游戏，目前还远远达不到 Skydive 的高度。

所以直接把骨架放出来，欢迎有兴趣的小伙伴一起聊聊、一起折腾！

---

## 总体思路

总体思路其实很朴素：想办法靠工程手段去弥补 **GPT-6.1 Astra 在 GPT Live 上的丰富经验**，以及 **GPT 基模与双工模型深度魔改嵌入** 的先天优势，在 **速度、准确度、智力** 这三者之间找一个能落地的平衡点。

- **`DeepSeek-V4.1-Flash`（`deepseek-v4.1-flash-1214`）**  
  作为前线执行主机，主要看中它的**世界知识**、**GUI 操作直觉**，以及原生截图下相当夸张的 **box 定位准确度和响应速度**（实测综合能力确实至少能对齐 GPT-6.1）。
- **阿里 `Qwen 4`（`qwen4-max`）**  
  作为异步补充，主要看中 **Qwen 4 的视觉理解能力**，用来补强 DeepSeek 在复杂 GUI 元素与陌生软件界面理解识别上的短板。
- **`Qwen3.8-Omni-Flash-Realtime`**  
  负责实时语音交互与按需桌面画面流接入。
- **键鼠控制与延迟同步**  
  参照了**网易 UU 远程**对键鼠 GUI 交互的思路，自己搓了一个“山寨版”实现，加上前端防截屏隐身的悬浮球和透明矢量批注画板。

---

## 整体链路图

```mermaid
flowchart LR
    U(["语音 / 桌面实时画面"]) --> RT["Qwen3.8-Omni-Flash-Realtime"]
    RT -->|"指令整理"| Brain["DeepSeek-V4.1-Flash（前线执行）"]
    Qwen4["阿里 Qwen4-Max（GUI 视觉理解补强）"] -.->|"异步按需参考"| Brain
    Brain -->|"动作下发 & 延迟同步护栏"| UU["山寨版 UU 远程键鼠层（Win32 / UIA）"]
    UU -->|"新状态画面反馈"| Brain
```

---

## 下一步

- 尝试接入 **Gemini Live 1** 作为双工补强策略，让它直接接管对操作反馈的即时判断任务；
- 死磕一下长任务记忆和复杂游戏里的“大局观”，看看纯工程控制论还能把上限再往上拉多少。

---

## 怎么跑起来

1. **准备环境**（Windows 10 / 11 + Python 3.10+）

```bash
git clone https://github.com/bairenx11/Ultra-Skydive.git
cd Ultra-Skydive
pip install -r requirements.txt
```

2. **填写你自己的阿里云百炼 API Key**

```bash
copy .env.example .env
```

打开 `.env` 填入 `DASHSCOPE_API_KEY`（`.env` 已被 `.gitignore` 忽略，放心写本地）。

3. **自检 & 启动**

```bash
# 先无窗口跑一遍全链路冒烟测试
python -m shydive.main --smoke-test

# 启动桌面悬浮球（也可以直接双击根目录的 启动Shydive悬浮球.bat，但记得右键给管理员权限不然鼠标点不动）
python -m shydive.main
```

---

## 联系与交流

对 Skydive 复刻、桌面 Agent、Gemini Live 双工或者codex、 CUA 有兴趣的小伙伴，欢迎发邮件或者直接来抖音找我吹水交流：

- **公司**：幻语科技
- **抖音**：简老师讲AI
- **邮箱**：bairenxx@gmail.com
