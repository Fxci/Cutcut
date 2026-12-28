# Cutcut · CS2 `.dem` 本地智能高光集锦剪辑工作台

Cutcut 是一款面向本地 Windows PC（推荐 RTX 5060 / 5070 等支持 NVENC 的显卡）的 CS2 `.dem` 智能高光自动剪辑工具，提供 **Cutcut Studio 原生桌面/网页控台** 与完整 **CLI 流水线**。现已实现 **无 OBS 原生录屏（v2B）**、**16:9 / 9:16 双格式导出** 与 **本地小模型 AI 导演推理（v2C）**，单窗口即可完成从 Demo 解析、自动录片到节奏卡点出片的全流程。

---

## 核心架构与目录结构

```text
  match.dem
      │
      ▼  [1. cutcut analyze]  (demoparser2 + 高光/残局/连杀聚类引擎)
  work/<项目名>/timeline.json      <-- 含精确 kill_markers.offset_sec，可人工或 UI 筛选
      │
      ▼  [2. cutcut record]   (CS2 -netconport + 原生 WGC/WASAPI 捕获器 -> FFmpeg NVENC，支持差量续录)
  video/<demo名>/clip01.mp4, clip02.mp4 ...
      │
      ├─► [3a. cutcut render]   (FFmpeg NVENC 原生裁剪拼接，支持 16:9 / 9:16 / both 双比例导出)
      │        └─ output/<项目名>_highlights[_9x16].mp4
      │
      └─► [3b. cutcut direct -> cutcut produce]   (本地小模型 / Codex / AGY 导演 + 风格库 + BGM 卡点)
               └─ output/[<子目录>/]<项目名>_director_plan.json & _fragmovie[_9x16].mp4
```

### 三层工作目录（可在 `cutcut.toml` 配置）
- `video/<demo名>/`：录制的原始高光片段，按 `plan.clips` 槽位稳定命名为 `clip01.mp4`、`clip02.mp4`…（差量续录与部分重录不互盖）。
- `work/<项目名>/`：所有中间产物（单局 `timeline.json`、联系表、导演日志与 Schema、`director_stage/`、`trimmed/`、缩略图缓存等）；仅在真正执行多局编排/渲染时，按对局集合哈希隔离生成 `work/compilation_<N>matches_<6位哈希>/`。
- `output/`（或自定义子目录如 `output/movie01/`）：仅存放最终交付物（`director_plan.json` 与成品 `.mp4`），支持多 BGM / 多版本并行产出。

### 核心能力一览
- **Cutcut Studio 四步控台（Web + 原生桌面 App）**
  - **四步向导**：`1 导入解析` → `2 选片录片`（支持差量续录与「重录已有」开关）→ `3 风格卡点`（多套风格库、本地小模型 / Codex / AGY / 本地规则切换、多子目录已存方案下拉、节拍步进轨与 60fps 踩拍微调）→ `4 压制导出`（三档画质预设、`16:9` / `9:16` / `双格式导出` 与竖屏构图模式切换）。
  - **原生窗口与独立 `.exe`**：`uv run cutcut app` 通过 `pywebview`（Edge WebView2）启动原生窗口；`scripts/build_exe.py` 自动内嵌 `cutcut-capture.exe` 打包独立 Windows `.exe`。
- **v1 + v2B · 解析与无 OBS 原生自动录制**
  - **`.dem` 解析与高光识别**：基于 Rust 内核 `demoparser2`，识别多杀（默认 3K/4K/ACE，可选 `--min-kills` / `--fast-2k`）、1vN 残局获胜与特殊标签（`HS`/`NOSCOPE`/`SMOKE`/`BLIND`/`WALLBANG`/`AIR`），过滤热身与刀局重启，并带末回合 `total_ticks` 尾段保护。
  - **原生 WGC + WASAPI 进程回环采集（默认，无需 OBS）**：内置 Rust 轻量捕获器 `src/cutcut/recorder/bin/cutcut-capture.exe`（零第三方运行时 DLL 依赖），按 `cs2.exe` 窗口 `HWND` 走 Windows Graphics Capture（无光标、隐藏 Win11 黄框、Per-Monitor V2 DPI 感知 + GPU 客户区去标题栏裁剪），按 `PID` 走 WASAPI Process Loopback 仅采 CS2 进程树音频（彻底隔离微信/音乐/浏览器杂音），双命名管道直连 FFmpeg NVENC 原子落盘；同时保留 `[recorder].backend = "obs"` 可一键回退。
  - **CS2 自动化与断点续录**：自动暂存外部/中文路径 `.dem`、处理 `-perfectworld`/`-worldwide`、屏蔽失焦静音/中文教学弹窗/5E 道具轨迹预览、兼容 Source 2 `demo_gototick` 跳转对齐容差与末回合提前收尾；每录完 1 段立即写回 `timeline.json` 与 `(start_tick, end_tick)` 指纹，中断后再次点击录制自动差量跳过已录片段（整局已录直接跳过不拉起 CS2）。
- **v2A + v2C · 本地小模型 AI 导演与 16:9 / 9:16 双格式导出**
  - **本地小模型导演（默认 `provider = "local"`）**：零 PyTorch/CUDA 依赖，原生对接 OpenAI 兼容本地接口（**Ollama / llama-server / LM Studio**），针对 7B–14B 小模型提供精简 Schema、节拍窗口压缩、`json_schema -> json_object` 自动降级、Qwen3/DeepSeek `<think>` 思考块剥离、1 次校验自修复，并支持推理结束后自动向 Ollama 发送 `keep_alive = 0` 立即释放显存；保留 `codex` / `agy` / `manual` / `rule` 随时切换。
  - **16:9 / 9:16 双格式导出**：`cutcut produce`、`cutcut render` 与 Studio 步骤 4 均支持 `--aspect 16:9 | 9:16 | both`（一次输出横屏与 `_9x16.mp4` 竖屏两份成品）；竖屏提供 **`blur_pad`**（默认：完整 16:9 画面居中 + 暗化高斯模糊背景，完整保留右上角击杀栏与小地图）与 **`crop`**（准星居中全屏竖裁），片头/片尾卡片自动适配竖屏比例并防文字裁切。
  - **风格库与 60fps 卡点包装**：内置 `native`、`imported` 及自定义 `beat_sync` 等风格库；支持因果前缀和 Drop 检测、末杀/主杀自适应 60fps 踩拍对齐、`amix + alimiter` 防削波混音、结尾慢动作、`ffprobe` 音画时长校验与 `dataset/director_runs.jsonl` 语料留存。

---

## 快速上手

### 1. 日常免命令行启动（推荐：直接双击 `Cutcut.exe`）
- **从 GitHub Release 下载（终端用户推荐）**：下载 `Cutcut-vX.Y.Z-win64.zip` 并**整包解压**（保留 `Cutcut.exe`、`_internal/` 与 `styles/` 在同一目录），直接双击 **`Cutcut.exe`** 即可启动；
  - 首次启动会自动检测系统与本地目录是否存在 `ffmpeg`/`ffprobe`：若新电脑尚未安装，会弹出原生确认窗，点击「确定」即自动下载官方静态版至本地 `bin/` 目录（免管理员权限、不改动系统环境变量，下载约 100 MB、解压仅保留 `ffmpeg.exe` 与 `ffprobe.exe` 约 200~280 MB）；点击「取消」则直接关闭并退出进程。
- **从源码自行构建（开发者）**：在 Windows 台式机首次拉取代码后执行一次打包，之后**无需再开 CMD 或 PowerShell 执行 `uv run cutcut app`**，直接双击 **`dist\Cutcut\Cutcut.exe`**（或固定到底部任务栏）即可启动：
```powershell
# 仅首次构建或更新代码后执行一次（加 --zip 同步生成 Release 压缩包）
uv sync --python 3.13 --extra dev --extra build --frozen
uv run --extra build python scripts/build_exe.py --zip
```
- 打包产物 `dist\Cutcut\Cutcut.exe` 自动内嵌原生无 OBS 录屏器 `cutcut-capture.exe`、专属多分辨率图标与 `styles/` 预设；
- 在仓库内双击会自动识别根目录已有 `cutcut.toml` / `video/` / `work/` / `output/` / `bgm/`；将整个 `dist\Cutcut\` 目录复制到其他位置首次双击时，会自动生成默认 `cutcut.toml` 与工作目录，出错时也会弹出原生错误对话框并写入 `cutcut_desktop_error.log` 便于排查。

### 2. 开发 / 命令行环境安装（需 `uv`，台式机推荐 Python 3.13）
```powershell
# 基础 CLI + Web UI + 开发测试
uv sync --extra dev

# 启用原生桌面窗口（开发调试用 uv run cutcut app）
uv sync --python 3.13 --extra dev --extra desktop --frozen

# 启用独立 Windows .exe 打包（scripts/build_exe.py）
uv sync --extra build
```

### 3. 初始化配置与环境体检
```powershell
uv run cutcut init
uv run cutcut doctor
```
运行 `cutcut doctor` 可一次性检查 `demoparser2`、FFmpeg/NVENC、CS2 路径、原生录屏（Windows Build 与 `cutcut-capture.exe`）、本地小模型服务状态与可选 `agy`/`codex` CLI。

---

## 使用注意事项（必读）

### 1. CS2 路径、区服与录片窗口设置
- **路径层级务必准确**：在 `cutcut.toml` 的 `[cs2]` 中修改为本机实际 Steam 路径（缺省为 C 盘默认路径）：
  ```toml
  [cs2]
  exe_path = 'D:\SteamLibrary\steamapps\common\Counter-Strike Global Offensive\game\bin\win64\cs2.exe'
  csgo_dir = 'D:\SteamLibrary\steamapps\common\Counter-Strike Global Offensive\game\csgo'
  region = "perfectworld"   # 国服填 "perfectworld"，国际服填 "worldwide"，不指定留空 ""
  ```
- **提前登录 Steam**：自动拉起 `cs2.exe` 需要本机 Steam 客户端已处于登录状态。
- **录片期间不要最小化 CS2 窗口**：Windows Graphics Capture（WGC）支持窗口被遮挡，但**无法采集已最小化的窗口**（遇到最小化会报错提示）。
- **显存与自动退出**：默认 `quit_after_record = true` 会在时间线录完或异常中止后退出 CS2，避免与后续本地大模型推理或 NVENC 渲染争抢显存；如需跨任务复用客户端可改为 `false`。
- **差量续录说明**：默认自动跳过已存在且 `(start_tick, end_tick)` 未改动的已录片段；如改动过某段高光的入出点会自动仅重录该段，如需强制覆盖全部已录片段，CLI 加 `--force`，Studio 步骤 2 勾选「重录已有」。

### 2. 原生无 OBS 录屏（Windows 版本与回退）
- **系统版本要求**：WASAPI 进程级音频回环（仅录 `cs2.exe` 音频）需要 **Windows 11（或 Windows 10 Build 20348+）**。
  - 若机器为老版 Win10（Build 19045 及以下），请将 `[recorder].audio_mode = "none"`，或改回 `[recorder].backend = "obs"` 使用 OBS 回退模式。
- **无需安装 Rust**：仓库已预置编译好的 `src/cutcut/recorder/bin/cutcut-capture.exe`（仅依赖纯 Windows 系统 DLL），台式机 `git pull` 后直接可用；如需自行修改并重编译原生捕获器，源码位于 `native/cutcut-capture/`。
- **FFmpeg 依赖**：原生录屏与成片渲染均需 `ffmpeg` 与 `ffprobe`。双击 `Cutcut.exe` 时若检测到缺失会弹窗引导一键自动下载到 Cutcut 本地 `bin/` 目录；CLI 模式下也可手动运行：
  ```powershell
  winget install Gyan.FFmpeg
  ```
  安装完成后**重开终端**即可生效（或在 `[render]` 中配置 `ffmpeg_path` / `ffprobe_path` 绝对路径）。

### 3. 本地小模型导演配置（Ollama / llama-server / LM Studio，推荐默认）
Cutcut 默认使用 `[director].provider = "local"`，通过 OpenAI 兼容 HTTP 接口对接本地推理服务，免外部 CLI 与云端费用：

- **显卡与模型推荐（Ollama）**：
  - **RTX 5070 12GB**：优先 `qwen3:14b`（选片与长片拆子切片推理最强）或 `qwen2.5:14b`（无思考链、5–15 秒极速出方案、JSON 最稳）；
  - **RTX 5060 8GB / 10+ 局超大合辑**：推荐 `qwen3:8b` 或 `qwen2.5:7b`（显存余量充足）；
  - **需看九宫格联系表踢黑屏/白闪坏片（多模态）**：推荐 `qwen2.5vl:7b`（或 `gemma3:12b`），并在 `cutcut.toml` 中将 `local_vision = true`。
  ```powershell
  ollama pull qwen3:14b
  # 或速度优先：
  ollama pull qwen2.5:14b
  ```
- **务必调大 Ollama Context Length（关键）**：
  - Ollama 默认 `4096` 上下文**不够用**（多局 Brief + 思考链 + JSON 会被静默截断）。请在 Ollama App 设置中将 Context Length 调至 **`16384`**（单局为主至少 `8192`）。
- **RTX 5070 12GB 跑 14B + 16k 上下文显存优化（推荐）**：
  在 PowerShell 执行一次（写入用户环境变量、重启电脑仍保留），随后**右键托盘 Quit Ollama 彻底退出并重启 Ollama**：
  ```powershell
  setx OLLAMA_FLASH_ATTENTION 1
  setx OLLAMA_KV_CACHE_TYPE q8_0
  ```
  开启后 16k 上下文 KV Cache 显存减半；推理时可新开终端执行 `ollama ps`，确认 `PROCESSOR` 为 **`100% GPU`**。
- **推理后自动释放显存**：
  `[director].local_unload_after = true`（默认开启），每次导演推理完成或中止后会自动调用 Ollama `keep_alive = 0` 立刻卸载模型，无需退出 Ollama 即可释放约 10GB 显存供 FFmpeg NVENC 或 CS2 使用。
- **`cutcut.toml` 示例**：
  ```toml
  [director]
  provider = "local"
  local_base_url = "http://127.0.0.1:11434/v1"   # Ollama 11434 / LM Studio 1234 / llama-server 8080
  local_model = "qwen3:14b"
  local_api_key = ""
  local_vision = false                           # 使用 qwen2.5vl:7b 等多模态模型时设为 true
  local_temperature = 0.2
  local_unload_after = true
  # 可选：若不用 Ollama，可配本地 llama-server.exe 命令由 Cutcut 按需拉起并在用完后自动退出
  local_server_cmd = []
  ```

### 4. 配置 Codex / AGY 外部 CLI 导演（可选回退）
如果希望在复杂多局精剪时切换回云端强模型（如 `codex` / `agy`），无需改代码，在 Studio 步骤 3 直接点选或在 `cutcut.toml` 中配置即可：
- **环境探测顺序**：`execution_env = "auto"` 会优先调用 Windows 原生 `PATH` 中的 `codex`（`codex.CMD`）或 `agy`（`agy.EXE`），找不到时自动桥接 WSL2（默认发行版 `wsl_distro = "Ubuntu-22.04"`）；也可显式指定 `"native"` 或 `"wsl"`。
- **前置要求**：对应 CLI 必须已在相应环境（Windows 或 WSL2）安装并完成账号登录鉴权；可通过 `uv run cutcut doctor` 确认探测状态。
- **模式与超时**：`mode = "deep"`（默认）会挂载联系表图片并允许深度精剪，多局合辑建议保留 `timeout_sec = 600`；追求速度可切 `--mode fast --timeout 180`（纯 Brief + 联系表快速编排，约 40s 出方案）。
- **风格目录注意**：`[director].styles_dir` 应保持为目录名（默认 `"styles"`），不要误填为某个具体风格名；切换默认风格请改 `default_style` 或执行 `uv run cutcut style use <风格名>`。

### 5. OBS 回退模式（仅当 `[recorder].backend = "obs"` 时需要）
默认原生录屏**完全不需要安装或打开 OBS**。仅在老版 Win10 或特殊排障场景下将 `[recorder].backend = "obs"` 时，需要：
- 打开 OBS Studio 28+，添加「游戏采集」源并明确锁定 `cs2.exe` 窗口；
- 菜单栏 **工具 → WebSocket 服务器设置** 勾选开启（默认端口 `4455`），如设了密码同步填入 `[obs].password`。

---

## 完整常用命令

```powershell
# 1) 启动 Cutcut Studio 控台 / 打包独立 .exe
uv run cutcut app                                       # 原生桌面窗口（推荐）
uv run cutcut ui                                        # 浏览器控台
uv run cutcut ui D:\demos\mirage.dem --player "PlayerName"
uv run --extra build python scripts/build_exe.py        # 输出 dist/Cutcut/Cutcut.exe（自动内嵌捕获器）

# 2) v1 / v2B 基础流水线（解析 -> 原生差量录片 -> 原生拼接）
uv run cutcut analyze D:\demos\demo01.dem -p "PlayerName" --fast-2k --markers
uv run cutcut inspect work\demo01\timeline.json
uv run cutcut record work\demo01\timeline.json          # 默认差量跳过已录片段，逐段实时保存
uv run cutcut record work\demo01\timeline.json --force  # 强制覆盖重录全部已选片段
uv run cutcut render work\demo01\timeline.json
uv run cutcut render work\demo01\timeline.json --aspect both --vertical-layout blur_pad
uv run cutcut run D:\demos\demo01.dem -p "PlayerName"   # 一键三步全流程

# 离线演练（不启动 CS2 / FFmpeg）
uv run cutcut record work\demo01\timeline.json --dry-run
uv run cutcut render work\demo01\timeline.json --dry-run

# 3) 风格库管理
uv run cutcut style list
uv run cutcut style show beat_sync
uv run cutcut style import references\beat_sync\*.mp4 --name beat_sync --provider local --use
uv run cutcut style create my_style --from beat_sync
uv run cutcut style use native
uv run cutcut style delete my_style

# 4) AI 导演多局编排（支持 local / codex / agy / manual / rule）
uv run cutcut merge work\demo01 work\demo02 -o work\custom\timeline.json
uv run cutcut direct work\demo01 work\demo02 --bgm bgm\track01.mp3 --style beat_sync --provider local
uv run cutcut direct work\demo01 work\demo02 --bgm bgm\track01.mp3 --style beat_sync --provider codex --mode fast --timeout 180 -o output\movie01\director_plan.json

# 5) 压制导出（16:9 / 9:16 / 双格式 + 60fps 踩拍校准）
uv run cutcut produce output\movie01\director_plan.json --snap-beats
uv run cutcut produce output\movie01\director_plan.json --snap-beats --aspect both --vertical-layout blur_pad
uv run cutcut produce output\movie01\director_plan.json --snap-beats --aspect 9:16 --vertical-layout crop
uv run cutcut produce output\movie01\director_plan.json --snap-beats --bgm-shift -0.05 --beat-debug
```

---

## 离线代码检查与测试

开发机无需安装 CS2、OBS、FFmpeg 或 Ollama 即可运行完整离线校验：

```powershell
uv run --frozen ruff check src tests scripts
uv run --frozen pytest -v
```

---

## 迭代路线图
- **v1（已完成）**：CS2 `.dem` 解析 → CS2 Netcon 自动录制 → FFmpeg NVENC 原生集锦 CLI。
- **v2A + Studio（已完成）**：Cutcut Studio 四步控台（Web + `pywebview` 桌面窗口 + `.exe` 打包）、三层目录隔离、多套风格库与 AI 导演编排（`codex` / `agy` / `manual` / `rule`）、多局合辑与 60fps 自动踩拍。
- **v2B（已完成）**：**去除 OBS 依赖**——自研 Rust `cutcut-capture.exe`（WGC 窗口采集 + WASAPI 进程级音频回环 + DPI 客户区去标题栏裁剪直连 FFmpeg NVENC）、末回合保护、Source 2 跳转容差与差量断点续录。
- **v2C（已完成）**：**16:9 / 9:16 双格式导出**（`blur_pad` / `crop` + 竖屏自适应片头片尾）与 **本地小模型 AI 导演**（Ollama / llama-server / LM Studio 接入、精简 Schema、`<think>` 剥离、自修复与推理完自动卸载显存）。
- **后续规划**：v2B.5 GSI 状态辅助门控、基于 `dataset/director_runs.jsonl` 积累真实语料后的 8B 本地导演模型 LoRA 审美微调、多游戏扩展。

---

## 开源协议

本项目基于 **[GNU General Public License v3.0 (GPL-3.0-only)](LICENSE)** 开源发布。你可以自由使用、学习、修改与再分发本项目；如分发修改后的版本或二进制产物，请遵循 GPL-3.0 条款保持同协议开源并附带完整许可证文本。

*注：发行版压缩包不内置 FFmpeg 二进制文件；首次启动检测缺失时，经用户确认后由本机单独下载官方发行版到 `bin/` 目录并以独立进程调用。*
