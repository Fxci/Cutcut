# Cutcut · CS2 `.dem` 本地智能高光集锦剪辑工具（v1）

Cutcut 是一款面向本地 PC（推荐 RTX 5060 / 5070 等支持 NVENC 的显卡）的游戏高光自动剪辑命令行工具。

**v1 聚焦 CS2 `.dem` 自动出片（保留游戏原生画面与原生音效）**，采用三段式解耦架构，并为后续迭代 **v2（BGM 鼓点卡点、击杀字幕特效、竖屏裁剪、HLAE 后端、LoL 扩展）** 预留了精确到毫秒的击杀锚点数据（`kill_markers`）。

---

## 核心架构

```text
  match.dem
      │
      ▼  [阶段 1: cutcut analyze]  (demoparser2 + 高光/残局/连杀聚类引擎)
  timeline.json   <-- 可人工微调：把不想要片段的 "selected" 改成 false
      │
      ▼  [阶段 2: cutcut record]   (CS2 -netconport TCP 控制 + OBS WebSocket v5)
  raw_clips/*.mp4
      │
      ▼  [阶段 3: cutcut render]   (FFmpeg + RTX NVENC 单次裁剪 + 无损 concat 拼接)
  match_highlights.mp4
```

### v1 已实现功能
- **精准 `.dem` 解析**：基于 Rust 内核的 `demoparser2`，提取回合起止、炸弹事件、全场存活名单与击杀详情，自动过滤热身局与刀局重启。
- **高光与残局识别**：
  - 单局多杀（默认 3K / 4K / ACE，可自定义 `--min-kills`）；
  - **1vN 残局获胜检测**（1v2 ~ 1v5，即使击杀数低于多杀阈值也会自动保留）；
  - 击杀高光标签（爆头 `HS`、盲狙 `NOSCOPE`、穿烟 `SMOKE`、全白盲杀 `BLIND`、穿墙 `WALLBANG`、空中击杀 `AIR`）与综合观赏度评分；
  - **同回合防拖沓智能拆段**：同回合两次击杀间隔超过 12 秒（如转点跑图）自动拆成紧凑两段，跳过垃圾时间。
- **v2 预留锚点**：每个片段在 `timeline.json` 中都保存了每一杀的精确 `offset_sec`，后续接 BGM 卡点和击杀特效无需重新识别视频。
- **CS2 + OBS 自动化录制**：
  - 外部路径/中文路径 `.dem` 自动暂存到 CS2 `game/csgo/` 目录，避免 `playdemo` 路径报错；
  - 通过 `-netconport` 发送 `demo_gototick`、`spec_mode 1` 和 `spec_player`，用 `demo_marktick` 核对 Demo 加载、跳转及录制进度。
  - 通过 OBS 内置 WebSocket v5 自动启停录制并回传原片路径。
- **FFmpeg + RTX NVENC 极速出片**：自动探测 `h264_nvenc`（支持 `hevc_nvenc` / `av1_nvenc` / `libx264` 降级），精确裁去跳转缓冲帧后无损拼接，完整保留游戏原生音画。

---

## 快速上手

### 1. 安装依赖（已安装 `uv`）
```powershell
uv sync --extra dev
```

### 2. 生成配置并体检环境
```powershell
uv run cutcut init
uv run cutcut doctor
```

### 3. 准备本地运行环境（正式出片前）
1. **FFmpeg**：运行 `winget install Gyan.FFmpeg`（安装后重开终端即可识别，RTX 5060/5070 自动启用 `h264_nvenc`）。
2. **OBS Studio（28+）**：
   - 添加「游戏采集」源并锁定 CS2 窗口，确保桌面音频正常；
   - `cutcut doctor` 只读检查当前节目场景的直接采集源。非直播时，`record` 自动关闭并保存明确绑定 `cs2.exe` 的游戏或窗口采集源的「捕获光标」。直播、显示器采集、自动匹配窗口或嵌套场景请手动取消勾选「捕获光标」。
   - 默认 `hide_demoui = true` 会隐藏 Demo 底栏和观战快捷键。整条时间线录完后，Cutcut 向本次播放 Demo 的 CS2 客户端发送 `quit`，包括录制前已启动的客户端。需要跨任务复用客户端时可在 `[cs2]` 设置 `quit_after_record = false`。
   - 默认第一人称会执行 `crosshair 1`，沿用游戏的准星样式。若无法确认 Demo 正在推进或未到达目标 tick，录制将报错停止。录制时会更新 CS2 的 Demo 标记点。
   - 菜单栏 **工具 → WebSocket 服务器设置** → 勾选「开启 WebSocket 服务器」（默认端口 `4455`），若设置了密码请填入 `cutcut.toml` 的 `[obs].password`。
3. **CS2**：将 `cs2.exe` 与 `game\csgo` 路径填入 `cutcut.toml` 的 `[cs2]` 段，并按需设置 `region = "perfectworld"`（国服）或 `"worldwide"`（国际服）以跳过启动选服弹窗。

---

## 常用命令

```powershell
# 启动本地可视化时间轴界面（自动打开浏览器，支持全量击杀/死亡打点、拖拽入出点、一键出片）
uv run cutcut ui
uv run cutcut ui D:\demos\mirage.dem --player "你的游戏名或SteamID"

# 一键全流程（解析 -> 录制 -> 渲染导出原生集锦）
uv run cutcut run D:\demos\mirage.dem --player "你的游戏名或SteamID"

# v2A · 多套风格库管理 & 外挂式 AI Director
# 默认自带两套风格库：
#   - native   （默认，内置受保护）：顺序剪辑、无转场特效、无片头片尾、完整保留游戏原生画面与音效
#   - imported （自定义导入槽位）：导入你的参考集锦视频后提取风格参数，也可随时新建第 3/4 套风格
uv run cutcut style list
uv run cutcut style show native

# 1. 导入参考视频到 imported（支持单文件、多文件、目录或通配符；加 --use 可同时切换为默认风格）
uv run cutcut style import references\my_style --name imported --provider agy
# 也可以新建更多独立风格库，例如 phonk_fast / cinematic：
uv run cutcut style import references\phonk\*.mp4 --name phonk_fast --provider agy
uv run cutcut style use imported

# 2. 生成导演方案（支持单局或多局合辑：直接传多个 timeline.json、对局目录或通配符）
uv run cutcut direct output\mirage\timeline.json --style native --provider rule
uv run cutcut direct output\m1 output\m2 --bgm bgm\track.mp3 --style beat_sync --provider codex
# 默认 --mode deep（深度精剪，超时 600s）；如需快速纯编排可加 --mode fast（并可用 --timeout 覆盖超时）：
uv run cutcut direct output\m1 output\m2 --bgm bgm\track.mp3 --style beat_sync --provider codex --mode fast --timeout 180
# 也可以先合并为一份总时间轴以便 inspect 筛选，再送入 direct 或 render：
uv run cutcut merge output\m1 output\m2 -o output\weekend\timeline.json

# 3. FFmpeg NVENC 渲染最终成片（native 走无损拼接纯原生画面；特效风格自动渲染片头片尾/转场/BGM）
uv run cutcut produce output\compilation_2matches\director_plan.json

# 分步执行（推荐：先看高光清单，人工在 timeline.json 里删减后再录）
uv run cutcut analyze D:\demos\mirage.dem -p "你的游戏名" --markers
uv run cutcut inspect output\mirage\timeline.json
uv run cutcut record output\mirage\timeline.json
uv run cutcut render output\mirage\timeline.json

# 离线演练（未装 CS2 / OBS / FFmpeg 时可预览全部录制指令与 FFmpeg 命令）
uv run cutcut record output\mirage\timeline.json --dry-run
uv run cutcut render output\mirage\timeline.json --dry-run
```

---

## 离线测试

不依赖 CS2、OBS 或 FFmpeg 即可运行完整单元测试与本地 Mock TCP/OBS 集成测试：

```powershell
uv run pytest -v
```

---

## 迭代路线图
- **v1（已完成）**：CS2 `.dem` 解析 → CS2 Netcon + OBS 录制 → FFmpeg NVENC 原生集锦 CLI + 本地可视化时间轴（含全量击杀与死亡时间点）。
- **v2A（当前已完成）**：外挂式 AI Director（支持 Windows 原生与 WSL2 `Ubuntu-22.04` 自动桥接 `agy` / `codex` CLI，及 `manual` / `rule` 后端）、参考视频风格配方提炼（`style-extract`）、纯 NumPy BGM 节拍/Drop 检测、Pillow 片头片尾卡片、6 种转场与枪声 BGM 闪避混音，并自动落盘 `dataset/` 语料。
- **v2B（下一步计划）**：**去除 OBS 依赖**——内置 Windows 原生 WGC 窗口画面采集 + WASAPI 进程级仅录 `cs2.exe` 音频 + 内嵌 FFmpeg NVENC，迈向双击即用的独立桌面 App。
- **未来规划**：
  - 横屏（16:9）/ 竖屏（9:16）一次选片双格式导出；
  - 两段式「粗录 → 精剪」视频联动时间轴（类剪映实时预览体验）；
  - 借助 `dataset/` 积累的导演数据，微调本地可运行于 RTX 5060 / 5070 的剪辑决策小模型；
  - LoL（Live Client Data API / 离线视频 CV）多游戏扩展。
