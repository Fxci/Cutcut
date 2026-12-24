# Cutcut · CS2 `.dem` 本地智能高光集锦剪辑工具

Cutcut 是一款面向本地 PC（推荐 RTX 5060 / 5070 等支持 NVENC 的显卡）的 CS2 `.dem` 高光自动剪辑命令行工具，支持从 **原生无特效集锦（v1）** 到 **外挂式 AI Director 卡点大片与多局合辑（v2A）** 的完整流水线。

---

## 核心架构

```text
  match.dem
      │
      ▼  [1. cutcut analyze]  (demoparser2 + 高光/残局/连杀聚类引擎)
  timeline.json   <-- 含精确 kill_markers.offset_sec，可人工或 UI 筛选
      │
      ▼  [2. cutcut record]   (CS2 -netconport TCP + OBS WebSocket v5)
  raw_clips/*.mp4
      │
      ├─► [3a. cutcut render]   (FFmpeg NVENC 原生裁剪 + 无损 concat 拼接)
      │        └─ match_highlights.mp4
      │
      └─► [3b. cutcut direct -> cutcut produce]   (AI Director + 风格库 + BGM 节拍)
               └─ compilation_fragmovie.mp4
```

### 已实现能力
- **v1 · 精准解析、自动录制与原生出片**
  - **`.dem` 解析**：基于 Rust 内核 `demoparser2`，提取回合起止、炸弹事件、存活名单与击杀详情，自动过滤热身局与刀局重启。
  - **高光与残局识别**：多杀（默认 3K/4K/ACE，可选 `--min-kills` / `--fast-2k`）、**1vN 残局获胜**（1v2~1v5）、特殊击杀标签（`HS`/`NOSCOPE`/`SMOKE`/`BLIND`/`WALLBANG`/`AIR`）、同回合长间隔自动拆段，并记录精确击杀锚点 `kill_markers.offset_sec`。
  - **CS2 + OBS 自动化录制**：外部/中文路径 `.dem` 自动暂存到 `game/csgo/`；通过 `-netconport` 下发 `demo_ui_mode 0`、`demo_gototick`、`spec_mode 1`、`spec_player` 与 `crosshair 1`，以 `demo_marktick` 核对加载、跳转与推进进度；非直播时自动关闭并保存明确绑定 `cs2.exe` 的 OBS 采集源「捕获光标」。
  - **FFmpeg + NVENC 导出**：自动探测 `h264_nvenc`（支持 `hevc_nvenc` / `av1_nvenc` / `libx264` 降级）并输出 `+faststart` MP4。
  - **本地可视化时间轴**：`cutcut ui` 支持全量击杀/死亡打点与拖拽入出点。
- **v2A · 外挂式 AI Director、风格库与多局合辑**
  - **多套风格库（`styles/*.json`）**：内置受保护 `native`（顺序剪辑、无特效/片头片尾/BGM，强制无损拼接）、待导入槽位 `imported`，以及任意自定义风格。
  - **免付费 API 编排后端**：复用 Windows 原生或 WSL2 `Ubuntu-22.04` 的 `agy` / `codex` CLI，及 `manual`（导出提示词套件）与 `rule`（纯本地离线卡点）；自动为 Codex 转换 OpenAI Strict Schema、通过 `-i` 挂载分页联系表。
  - **双工作模式**：`deep`（默认，600s 超时，允许核对原片关键帧与淘汰黑屏坏片）与 `fast`（快速纯编排，仅基于 Brief 与联系表输出 JSON）。
  - **BGM 卡点与包装**：纯 NumPy STFT 节拍与 Drop 检测、Pillow 片头片尾卡、6 种 `xfade` 转场与 `sidechaincompress` 枪声闪避混音；出片时通过 `ffprobe` 校验帧级音画时长；自动记录语料至 `dataset/director_runs.jsonl`。
  - **多局合辑**：`cutcut direct` / `cutcut render` 直接接收多个 `timeline.json`、对局目录或通配符，或先用 `cutcut merge` 合并后再筛选。

---

## 快速上手

### 1. 安装依赖（需 `uv`）
```powershell
uv sync --extra dev
```

### 2. 生成配置并体检环境
```powershell
uv run cutcut init
uv run cutcut doctor
```

### 3. 准备本地运行环境（正式出片前）
1. **FFmpeg**：运行 `winget install Gyan.FFmpeg`（重开终端即可识别，RTX 5060/5070 自动启用 `h264_nvenc`）。
2. **OBS Studio（28+）**：
   - 添加「游戏采集」源并锁定 `cs2.exe` 窗口，确保桌面音频正常；
   - `cutcut doctor` 只读检查当前节目场景的直接采集源；非直播时 `cutcut record` 自动关闭并保存明确绑定 `cs2.exe` 的游戏/窗口采集源的「捕获光标」；直播、显示器采集、自动匹配窗口或嵌套场景请手动取消勾选「捕获光标」；
   - 菜单栏 **工具 → WebSocket 服务器设置** → 勾选「开启 WebSocket 服务器」（默认端口 `4455`），若设置了密码请填入 `cutcut.toml` 的 `[obs].password`。
3. **CS2**：
   - 在 `cutcut.toml` 的 `[cs2]` 段配置 `exe_path`、`csgo_dir` 与区服 `region = "perfectworld"` / `"worldwide"`；
   - 默认 `hide_demoui = true` 在 `playdemo` 前发送 `demo_ui_mode 0` 并隐藏观战快捷键（`cl_spec_show_bindings 0`），第一人称下发送 `crosshair 1`；
   - 默认 `quit_after_record = true` 在整条时间线录完或异常中止后向当前 CS2 发送 `quit`（包含录制前已打开的客户端）；需跨任务复用客户端时请设为 `false`。
   - 若无法通过 `demo_marktick` 确认 Demo 正在推进或到达目标 tick，录制将报错停止；录制过程会更新 CS2 的 Demo 标记点。

---

## 常用命令

```powershell
# 本地可视化时间轴 UI
uv run cutcut ui
uv run cutcut ui D:\demos\mirage.dem --player "你的游戏名或SteamID"

# 一键全流程（解析 -> 录制 -> 原生无损集锦）
uv run cutcut run D:\demos\mirage.dem --player "你的游戏名或SteamID"

# 分步执行（推荐：先看高光清单再录）
uv run cutcut analyze D:\demos\mirage.dem -p "你的游戏名" --markers
uv run cutcut inspect output\mirage\timeline.json
uv run cutcut record output\mirage\timeline.json
uv run cutcut render output\mirage\timeline.json

# 离线演练（无需 CS2 / OBS / FFmpeg）
uv run cutcut record output\mirage\timeline.json --dry-run
uv run cutcut render output\mirage\timeline.json --dry-run

# v2A · 风格库管理
uv run cutcut style list
uv run cutcut style show native
uv run cutcut style import references\my_style --name imported --provider agy
uv run cutcut style import references\beat_sync\*.mp4 --name beat_sync --provider codex --use
uv run cutcut style create cinematic --from imported
uv run cutcut style use native
uv run cutcut style delete cinematic

# v2A · AI Director 编排（单局或多局合辑）
uv run cutcut direct output\mirage\timeline.json --style native --provider rule
uv run cutcut direct output\m1 output\m2 --bgm bgm\track.mp3 --style beat_sync --provider codex
# 可切换快速纯编排模式并覆盖超时：
uv run cutcut direct output\m1 output\m2 --bgm bgm\track.mp3 --style beat_sync --provider codex --mode fast --timeout 180
# 或先合并多局时间轴再筛选 / 编排：
uv run cutcut merge output\m1 output\m2 -o output\weekend\timeline.json

# v2A · FFmpeg NVENC 渲染成片（native 走无损拼接纯原生画面；特效风格渲染片头片尾/转场/BGM）
uv run cutcut produce output\compilation_2matches\director_plan.json
```

---

## 常用配置要点（`cutcut.toml`）

- `[highlight]`：`include_fast_2k = true` 可对 CLI 与 `cutcut ui` 永久开启极速 2K。
- `[cs2]`：`region = "perfectworld" | "worldwide"`、`spec_mode = 1`、`hide_demoui = true`、`quit_after_record = true`。
- `[render]`：默认 `cq = 19` 偏存档画质（1080p60 体积较大）；用于微信/网页等网络传输时可改为 `cq = 24~27`（或 `encoder = "libx264"`、`crf = 22~25`）、`audio_bitrate = "160k"`。
- `[director]`：`provider = "agy" | "codex" | "manual" | "rule"`、`mode = "deep" | "fast"`、`timeout_sec = 600`、`execution_env = "auto"`、`wsl_distro = "Ubuntu-22.04"`、`styles_dir = "styles"`（请保持为风格目录名，不要填成具体风格名）、`default_style = "native"`。

---

## 离线测试与代码检查

不依赖 CS2、OBS 或 FFmpeg 即可运行单元测试与本地 Mock TCP/OBS 集成测试：

```powershell
uv run ruff check src tests
uv run pytest -v
```

---

## 迭代路线图
- **v1（已完成）**：CS2 `.dem` 解析 → CS2 Netcon + OBS 录制（含光标自动禁用与 `demo_marktick` 就绪门控）→ FFmpeg NVENC 原生集锦 CLI + 本地可视化时间轴。
- **v2A（已完成）**：外挂式 AI Director（`agy` / `codex` / `manual` / `rule`、`deep`/`fast` 双模式、全曲节拍与分页联系表）、多套风格库管理、多局合辑、NumPy BGM 节拍/Drop 检测、Pillow 片头片尾卡、6 种转场与枪声闪避混音、`ffprobe` 时长校验与 `dataset/` 语料记录。
- **v2B（下一步）**：**去除 OBS 依赖**——Windows 原生 WGC 窗口采集 + WASAPI 进程级仅录 `cs2.exe` 音频 + 内嵌 FFmpeg NVENC，迈向双击即用的独立桌面 App。
- **远期暂缓**：16:9 / 9:16 双格式导出、两段式「粗录 → 视频联动精剪」时间轴、利用 `dataset/` 微调本地 RTX 5060 / 5070 剪辑小模型、LoL 多游戏扩展。
