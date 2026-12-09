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
  - 通过 `-netconport` TCP 发送 `demo_gototick`、`spec_mode 4`、`spec_player`，并主动轮询 `demo_info` 精确同步录制结束 tick；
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
   - 菜单栏 **工具 → WebSocket 服务器设置** → 勾选「开启 WebSocket 服务器」（默认端口 `4455`），若设置了密码请填入 `cutcut.toml` 的 `[obs].password`。
3. **CS2**：将 `cs2.exe` 与 `game\csgo` 路径填入 `cutcut.toml` 的 `[cs2]` 段，并按需设置 `region = "perfectworld"`（国服）或 `"worldwide"`（国际服）以跳过启动选服弹窗。

---

## 常用命令

```powershell
# 启动本地可视化时间轴界面（自动打开浏览器，支持全量击杀/死亡打点、拖拽入出点、一键出片）
uv run cutcut ui
uv run cutcut ui D:\demos\mirage.dem --player "你的游戏名或SteamID"

# 一键全流程（解析 -> 录制 -> 渲染导出）
uv run cutcut run D:\demos\mirage.dem --player "你的游戏名或SteamID"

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
- **v1（当前）**：CS2 `.dem` 解析 → CS2 Netcon + OBS 录制 → FFmpeg NVENC 原生集锦 CLI。
- **v2（规划）**：基于 `kill_markers.offset_sec` 实现 **BGM 鼓点自动卡点**、击杀连杀字幕/慢动作特效、16:9 转 9:16 竖屏适配。
- **v3（规划）**：HLAE 高帧率录制后端、本地可视化 Web 界面、LoL（Live API / 离线视频 CV）扩展。
