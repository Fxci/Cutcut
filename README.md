# Cutcut · CS2 `.dem` 本地智能高光集锦剪辑工作台

Cutcut 是一款面向本地 Windows PC（推荐 RTX 5060 / 5070 等支持 NVENC 的显卡）的 CS2 `.dem` 智能高光自动剪辑工具，提供 **Cutcut Studio 桌面/网页控台** 与完整 **CLI 流水线**，覆盖从 **原生无特效集锦（v1）** 到 **外挂式 AI Director 卡点大片与多局合辑（v2A）** 的全流程。

---

## 核心架构与目录结构

```text
  match.dem
      │
      ▼  [1. cutcut analyze]  (demoparser2 + 高光/残局/连杀聚类引擎)
  work/<项目名>/timeline.json      <-- 含精确 kill_markers.offset_sec，可人工或 UI 筛选
      │
      ▼  [2. cutcut record]   (CS2 -netconport TCP + OBS WebSocket v5)
  video/<demo名>/clip01.mp4, clip02.mp4 ...
      │
      ├─► [3a. cutcut render]   (FFmpeg NVENC 原生裁剪 + 无损 concat 拼接)
      │        └─ output/<项目名>_highlights.mp4
      │
      └─► [3b. cutcut direct -> cutcut produce]   (AI Director + 风格库 + BGM 卡点)
               └─ output/[<子目录>/]<项目名>_director_plan.json & _fragmovie.mp4
```

### 三层工作目录（可在 `cutcut.toml` 配置）
- `video/<demo名>/`：OBS 自动录制的原始高光片段，统一按槽位命名为 `clip01.mp4`、`clip02.mp4`…（部分重录保留原槽位号，不互相覆盖）。
- `work/<项目名>/`：所有中间产物（`timeline.json`、联系表、AI 导演日志与 Schema、`director_stage/`、`trimmed/`、缩略图缓存等）。
- `output/`（或自定义子目录如 `output/movie01/`）：仅存放最终交付物（`director_plan.json` 与成品 `.mp4`），便于多 BGM / 多版本并行产出与对比。

### 已实现能力
- **Cutcut Studio 四步控台（Web + 原生桌面 App）**
  - **四步向导流水线**：`1 导入解析` → `2 选片录片`（画廊卡片挑选与状态跟踪）→ `3 风格卡点`（风格库切换、BGM 选择、自定义输出子目录、已保存方案切换、节拍步进轨与 60fps 踩拍微调）→ `4 压制导出`（轻快/平衡/存档三档画质预设与实时日志进度）。
  - **原生桌面模式 & 独立 `.exe`**：`uv run cutcut app` 通过 `pywebview`（Edge WebView2）启动原生桌面窗口；`scripts/build_exe.py` 支持通过 PyInstaller 打包免终端独立 `.exe`。
- **v1 · 精准解析、自动录制与原生出片**
  - **`.dem` 解析**：基于 Rust 内核 `demoparser2`，提取回合起止、炸弹事件、存活名单与击杀详情，自动过滤热身局与刀局重启。
  - **高光与残局识别**：多杀（默认 3K/4K/ACE，可选 `--min-kills` / `--fast-2k`）、**1vN 残局获胜**（1v2~1v5）、特殊击杀标签（`HS`/`NOSCOPE`/`SMOKE`/`BLIND`/`WALLBANG`/`AIR`）、同回合长间隔自动拆段，并记录精确击杀锚点 `kill_markers.offset_sec`。
  - **CS2 + OBS 自动化录制**：外部/中文路径 `.dem` 自动暂存到 `game/csgo/`；通过 `-netconport` 下发 `demo_ui_mode 0`、`snd_mute_losefocus 0`（防失焦静音）、`demo_gototick`、`spec_mode 1`、`spec_player` 与 `crosshair 1`，以 `demo_marktick` 核对加载、跳转与推进进度；非直播时自动关闭并保存明确绑定 `cs2.exe` 的 OBS 采集源「捕获光标」；停录后等待 OBS `output_active` 归零并执行最长 `10s` 文件锁重试，稳定覆写 `video/<demo名>/clip01.mp4` 等规范路径。
  - **FFmpeg + NVENC 导出**：自动探测 `h264_nvenc`（支持 `hevc_nvenc` / `av1_nvenc` / `libx264` 降级）并输出 `+faststart` MP4。
- **v2A · 外挂式 AI Director、风格库与多局合辑**
  - **多套风格库（`styles/*.json`）**：内置受保护 `native`（顺序剪辑、无特效/片头片尾/BGM，强制无损拼接）、待导入槽位 `imported`，以及任意自定义风格（如 `beat_sync`）；支持速度护栏（`min_clip_speed` / `max_clip_speed`，默认 `0.95~1.05`）、最低保留率护栏（`min_keep_ratio`，默认 `0.75`）、多杀连爆保护与风格驱动结尾慢动作（`outro_slowmo_sec` / `outro_slowmo_speed`）。
  - **免付费 API 编排后端**：复用 Windows 原生或 WSL2 `Ubuntu-22.04` 的 `agy`（通过 `stdin` 传提示词绕过 Windows 参数长度限制）与 `codex` CLI，及 `manual`（导出提示词套件）与 `rule`（纯本地离线卡点）；自动为 Codex 转换 OpenAI Strict Schema、通过 `-i` 挂载分页联系表。
  - **双工作模式与软超时保护**：`deep`（默认，600s 软超时，核对原片关键帧与淘汰黑屏坏片）与 `fast`（快速纯编排）；Studio 端超过设定时间后先弹窗展示最新进度而不强杀进程，用户确认后可按需点击「手动终止进程」。
  - **BGM 卡点与包装**：纯 NumPy STFT 节拍与 Drop 检测、60fps 帧级自动踩拍校准（`--snap-beats` / `--bgm-shift` / `--beat-debug` 节拍器滴答试听）、Pillow 片头片尾卡、6 种 `xfade` 转场与 `sidechaincompress` 枪声闪避混音；出片时通过 `ffprobe` 校验帧级音画时长；自动记录语料至 `dataset/director_runs.jsonl`。
  - **多局合辑与多方案并行**：`cutcut direct` / `cutcut render` 直接接收多个 `timeline.json`、对局目录或通配符，或先用 `cutcut merge` 合并；Studio 端可指定不同输出子目录（如 `movie01`、`movie02`）并行保存多套 BGM 导演方案与成片。

---

## 快速上手

### 1. 安装依赖（需 `uv`）
```powershell
# 基础 CLI + Web UI + 开发测试依赖
uv sync --extra dev

# 如需原生桌面窗口模式（uv run cutcut app）
uv sync --extra dev --extra desktop

# 如需打包独立 Windows .exe
uv sync --extra build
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
   - 默认 `hide_demoui = true` 在 `playdemo` 前发送 `demo_ui_mode 0` 并隐藏观战快捷键（`cl_spec_show_bindings 0`），自动发送 `snd_mute_losefocus 0` 防止后台失焦静音，第一人称下发送 `crosshair 1`；
   - 默认 `quit_after_record = true` 在整条时间线录完或异常中止后向当前 CS2 发送 `quit`（包含录制前已打开的客户端）；需跨任务复用客户端时请设为 `false`。
   - 若无法通过 `demo_marktick` 确认 Demo 正在推进或到达目标 tick，录制将报错停止；录制过程会更新 CS2 的 Demo 标记点。

---

## 常用命令

```powershell
# Cutcut Studio 原生桌面窗口（推荐） / 浏览器控台
uv run cutcut app
uv run cutcut ui
uv run cutcut ui D:\demos\mirage.dem --player "你的游戏名或SteamID"

# 打包独立 Windows .exe（输出到 dist/Cutcut/Cutcut.exe）
uv run --extra build python scripts/build_exe.py

# 一键全流程（解析 -> 录制 -> 原生无损集锦）
uv run cutcut run D:\demos\mirage.dem --player "你的游戏名或SteamID"

# 分步执行（推荐：先看高光清单再录）
uv run cutcut analyze D:\demos\mirage.dem -p "你的游戏名" --markers
uv run cutcut inspect work\mirage\timeline.json
uv run cutcut record work\mirage\timeline.json
uv run cutcut render work\mirage\timeline.json

# 离线演练（无需 CS2 / OBS / FFmpeg）
uv run cutcut record work\mirage\timeline.json --dry-run
uv run cutcut render work\mirage\timeline.json --dry-run

# v2A · 风格库管理
uv run cutcut style list
uv run cutcut style show native
uv run cutcut style import references\my_style --name imported --provider agy
uv run cutcut style import references\beat_sync\*.mp4 --name beat_sync --provider codex --use
uv run cutcut style create cinematic --from imported
uv run cutcut style use native
uv run cutcut style delete cinematic

# v2A · AI Director 编排（单局或多局合辑）
uv run cutcut direct work\mirage\timeline.json --style native --provider rule
uv run cutcut direct work\m1 work\m2 --bgm bgm\track.mp3 --style beat_sync --provider codex
# 可切换快速纯编排模式、覆盖超时或指定输出路径：
uv run cutcut direct work\m1 work\m2 --bgm bgm\track.mp3 --style beat_sync --provider codex --mode fast --timeout 180 -o output\movie01\director_plan.json
# 或先合并多局时间轴再筛选 / 编排：
uv run cutcut merge work\m1 work\m2 -o work\weekend\timeline.json

# v2A · FFmpeg NVENC 渲染成片（native 走无损拼接纯原生画面；特效风格支持 60fps 自动踩拍与节拍器核验）
uv run cutcut produce output\compilation_2matches_director_plan.json --snap-beats
uv run cutcut produce output\movie01\director_plan.json --snap-beats --bgm-shift -0.05 --beat-debug
```

---

## 常用配置要点（`cutcut.toml`）

- 顶层路径：`video_dir = "video"`、`workspace_dir = "work"`、`output_dir = "output"`。
- `[highlight]`：`include_fast_2k = true` 可对 CLI 与 Studio UI 永久开启极速 2K。
- `[cs2]`：`region = "perfectworld" | "worldwide"`、`spec_mode = 1`、`hide_demoui = true`、`quit_after_record = true`。
- `[render]`：默认 `cq = 19` 偏存档画质（1080p60 体积较大）；用于微信/网页等网络传输时可改为 `cq = 24~27`（或 `encoder = "libx264"`、`crf = 22~25`）、`audio_bitrate = "160k"`，或在 Studio 第 4 步直接选用「网络轻快」「标准平衡」「收藏高画质」预设。
- `[director]`：`provider = "agy" | "codex" | "manual" | "rule"`、`mode = "deep" | "fast"`、`timeout_sec = 600`、`execution_env = "auto"`、`wsl_distro = "Ubuntu-22.04"`、`styles_dir = "styles"`（请保持为风格目录名，不要填成具体风格名）、`default_style = "native"`。

---

## 离线测试与代码检查

不依赖 CS2、OBS 或 FFmpeg 即可运行单元测试与本地 Mock TCP/OBS 集成测试：

```powershell
uv run ruff check src tests scripts
uv run pytest -v
```

---

## 迭代路线图
- **v1（已完成）**：CS2 `.dem` 解析 → CS2 Netcon + OBS 录制（光标自动禁用、失焦不静音、`demo_marktick` 就绪门控、停录锁重试与 `clipNN.mp4` 规范落盘）→ FFmpeg NVENC 原生集锦 CLI。
- **v2A + Studio（已完成）**：Cutcut Studio 四步控台（Web + `pywebview` 原生桌面 App + PyInstaller `.exe` 打包）、三层目录隔离（`video/` / `work/` / `output/`）、外挂式 AI Director（`agy` stdin / `codex` / `manual` / `rule`、`deep`/`fast` 双模式、软超时弹窗与手动终止）、多套风格库与速度/保留率/结尾慢动作护栏、多局合辑与多子目录并行方案、60fps 自动踩拍与节拍器试听。
- **v2B（下一步）**：**去除 OBS 依赖**——Windows 原生 WGC 窗口采集 + WASAPI 进程级仅录 `cs2.exe` 音频 + 内嵌 FFmpeg NVENC，迈向双击即用的零外设独立桌面 App。
- **远期暂缓**：16:9 / 9:16 双格式导出、两段式「粗录 → 视频联动精剪」时间轴、利用 `dataset/` 微调本地 RTX 5060 / 5070 剪辑小模型、LoL 多游戏扩展。
