"""Configuration schema and TOML loader for Cutcut."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

_OUTPUT_SUBDIR_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9_\-\u4e00-\u9fff]{0,63}$")


def normalize_output_subdir(name: str | None) -> str | None:
    """Validate an optional output subdirectory name (e.g. `movie01`), blocking traversal."""
    if name is None:
        return None
    cleaned = name.strip()
    if not cleaned:
        return None
    if not _OUTPUT_SUBDIR_RE.match(cleaned):
        raise ValueError(
            f"无效的输出目录名 `{name}`：仅支持中英文、数字、下划线或短横线，"
            "不能包含路径分隔符或 `..`。"
        )
    return cleaned


class HighlightRulesConfig(BaseModel):
    """Rules controlling how CS2 highlights are detected and clustered."""

    min_kills_per_round: int = Field(default=3, ge=1, le=5)
    include_clutches: bool = True
    min_clutch_vs: int = Field(default=2, ge=1, le=5)
    include_fast_2k: bool = False
    fast_2k_window_sec: float = Field(default=2.5, gt=0.0)
    max_kill_gap_sec: float = Field(default=5.0, gt=0.0)
    pre_roll_sec: float = Field(default=3.5, ge=0.0)
    post_roll_sec: float = Field(default=2.5, ge=0.0)
    skip_warmup: bool = True
    ignore_teamkills: bool = True
    sort_by: Literal["chronological", "score"] = "chronological"
    max_clips: int | None = Field(default=None, ge=1)


class CS2Config(BaseModel):
    """Settings for launching and automating CS2 demo playback via -netconport."""

    exe_path: str = (
        r"C:\Program Files (x86)\Steam\steamapps\common\Counter-Strike Global Offensive"
        r"\game\bin\win64\cs2.exe"
    )
    csgo_dir: str = (
        r"C:\Program Files (x86)\Steam\steamapps\common\Counter-Strike Global Offensive"
        r"\game\csgo"
    )
    region: Literal["perfectworld", "worldwide", ""] = "perfectworld"
    netcon_host: str = "127.0.0.1"
    netcon_port: int = Field(default=2121, ge=1024, le=65535)
    launch_args: list[str] = Field(
        default_factory=lambda: [
            "-insecure",
            "-novid",
            "-sw",
            "-w",
            "1920",
            "-h",
            "1080",
            "+developer",
            "1",
        ]
    )
    auto_launch: bool = True
    quit_after_record: bool = True
    hide_hud: bool = False
    hide_demoui: bool = True
    disable_xray: bool = True
    disable_autodirector: bool = True
    mute_chat: bool = True
    spec_mode: int = Field(default=1, ge=0, le=7)
    seek_buffer_sec: float = Field(default=3.0, ge=0.0)
    seek_wait_sec: float = Field(default=2.5, ge=0.0)
    demo_load_wait_sec: float = Field(default=12.0, ge=0.0)
    demo_ready_timeout_sec: float = Field(default=45.0, ge=1.0)
    netcon_connect_timeout_sec: float = Field(default=60.0, ge=2.0)
    tick_poll_interval_sec: float = Field(default=0.15, ge=0.05)
    spec_command_template: str = 'spec_player "{player_name}"'
    extra_console_commands: list[str] = Field(default_factory=list)


class RecorderConfig(BaseModel):
    """Settings for choosing and configuring the clip recording backend."""

    backend: Literal["native", "obs"] = "native"
    capture_exe_path: str = ""
    capture_cursor: bool = False
    hide_border: bool = True
    crop_client_area: bool = True
    audio_mode: Literal["process_loopback", "none"] = "process_loopback"
    stop_timeout_sec: float = Field(default=15.0, ge=2.0)


class OBSConfig(BaseModel):
    """Settings for controlling OBS Studio via built-in obs-websocket v5."""

    host: str = "127.0.0.1"
    port: int = Field(default=4455, ge=1, le=65535)
    password: str = ""
    timeout_sec: float = Field(default=5.0, ge=1.0)
    post_stop_settle_sec: float = Field(default=1.0, ge=0.0)
    recording_dir: str | None = None


class RenderConfig(BaseModel):
    """Settings for FFmpeg clip trimming and final native compilation export."""

    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    encoder: Literal[
        "auto", "h264_nvenc", "hevc_nvenc", "av1_nvenc", "libx264", "copy"
    ] = "auto"
    nvenc_preset: str = "p6"
    cq: int = Field(default=19, ge=0, le=51)
    crf: int = Field(default=18, ge=0, le=51)
    audio_codec: str = "aac"
    audio_bitrate: str = "256k"
    fps: int | None = Field(default=60, ge=1)
    aspect_ratio: Literal["16:9", "9:16", "both"] = "16:9"
    vertical_layout: Literal["blur_pad", "crop"] = "blur_pad"
    crossfade_sec: float = Field(default=0.0, ge=0.0, le=2.0)
    trim_head_sec: float = Field(default=0.0, ge=0.0)
    normalize_audio: bool = False
    keep_raw_clips: bool = True


class DirectorConfig(BaseModel):
    """Settings for the pluggable AI Director (local LLM, agy/codex CLI, manual, or rule)."""

    provider: Literal["local", "agy", "codex", "manual", "rule"] = "local"
    mode: Literal["deep", "fast"] = "deep"
    local_base_url: str = "http://127.0.0.1:11434/v1"
    local_model: str = "qwen3:8b"
    local_api_key: str = ""
    local_vision: bool = False
    local_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    local_unload_after: bool = True
    local_server_cmd: list[str] = Field(default_factory=list)
    execution_env: Literal["auto", "native", "wsl"] = "auto"
    wsl_distro: str = "Ubuntu-22.04"
    agy_model: str = "gemini-4-neon"
    agy_effort: str = "medium"
    codex_model: str = ""
    codex_reasoning_effort: Literal["", "minimal", "low", "medium", "high", "xhigh"] = ""
    timeout_sec: int = Field(default=600, ge=15)
    styles_dir: str = "styles"
    default_style: str = "native"
    save_dataset: bool = True
    dataset_dir: str = "dataset"


class CutcutConfig(BaseModel):
    """Root application configuration."""

    workspace_dir: str = "work"
    video_dir: str = "video"
    output_dir: str = "output"
    highlight: HighlightRulesConfig = Field(default_factory=HighlightRulesConfig)
    recorder: RecorderConfig = Field(default_factory=RecorderConfig)
    cs2: CS2Config = Field(default_factory=CS2Config)
    obs: OBSConfig = Field(default_factory=OBSConfig)
    render: RenderConfig = Field(default_factory=RenderConfig)
    director: DirectorConfig = Field(default_factory=DirectorConfig)

    def model_post_init(self, context: object, /) -> None:
        ws = Path(self.workspace_dir)
        if "workspace_dir" in self.model_fields_set and ws.is_absolute():
            if "video_dir" not in self.model_fields_set:
                self.video_dir = str(ws.parent / "video")
            if "output_dir" not in self.model_fields_set:
                self.output_dir = str(ws.parent / "output")

    def project_work_dir(self, project_name: str) -> Path:
        """Intermediate workspace directory (`work/<project_name>`)."""
        return Path(self.workspace_dir) / project_name

    def clip_video_dir(self, demo_name: str) -> Path:
        """OBS raw clip directory (`video/<demo_stem>`)."""
        stem = Path(demo_name).stem
        if stem.endswith(".dem"):
            stem = stem[:-4]
        return Path(self.video_dir) / stem

    def director_plan_path(
        self,
        project_name: str,
        *,
        subdir: str | None = None,
    ) -> Path:
        """Final AI Director plan path under `output/` or `output/<subdir>/`."""
        clean_sub = normalize_output_subdir(subdir)
        if clean_sub:
            return Path(self.output_dir) / clean_sub / "director_plan.json"
        return Path(self.output_dir) / f"{project_name}_director_plan.json"

    def final_video_path(
        self,
        project_name: str,
        suffix: str = "_fragmovie.mp4",
        *,
        subdir: str | None = None,
    ) -> Path:
        """Final rendered MP4 deliverable path under `output/` or `output/<subdir>/`."""
        clean_sub = normalize_output_subdir(subdir)
        if clean_sub:
            return Path(self.output_dir) / clean_sub / f"{project_name}{suffix}"
        return Path(self.output_dir) / f"{project_name}{suffix}"

    @classmethod
    def load(cls, path: str | Path | None = None) -> CutcutConfig:
        """Load configuration from TOML file, falling back to defaults."""
        if path is None:
            default_path = Path("cutcut.toml")
            if default_path.exists():
                path = default_path
            else:
                return cls()

        cfg_path = Path(path)
        if not cfg_path.exists():
            raise FileNotFoundError(f"Config file not found: {cfg_path}")

        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        return cls.model_validate(raw)


EXAMPLE_TOML = """# Cutcut Configuration (CS2 .dem -> Native WGC/WASAPI or OBS -> FFmpeg NVENC)
# 三层目录分离：
# - video_dir:     录制的原始高光片段 (video/<demo名>/*.mp4)
# - workspace_dir: 中间工作文件 (work/<项目名>/timeline.json、联系表、stage/trimmed)
# - output_dir:    最终交付物 (output/<项目名>_director_plan.json 与成品 .mp4)
video_dir = "video"
workspace_dir = "work"
output_dir = "output"

[highlight]
# 单局至少多少杀才计入高光（默认 3K / 4K / ACE）
min_kills_per_round = 3
# 是否把 1vN 残局获胜也计入高光（即使该回合击杀数低于 min_kills_per_round）
include_clutches = true
min_clutch_vs = 2
# 是否把极速双杀（2.5秒内 2K）也计入高光
include_fast_2k = false
fast_2k_window_sec = 2.5
# 同一回合两次击杀间隔超过多少秒时，拆成两段紧凑镜头跳过跑图时间
max_kill_gap_sec = 5.0
# 首杀前摇 & 尾杀收尾（秒）
pre_roll_sec = 3.5
post_roll_sec = 2.5
skip_warmup = true
ignore_teamkills = true
# 排序方式: "chronological"（按回合顺序）或 "score"（按精彩度评分降序）
sort_by = "chronological"

[cs2]
exe_path = 'C:\\Program Files (x86)\\Steam\\steamapps\\common\\Counter-Strike Global Offensive\\game\\bin\\win64\\cs2.exe'
csgo_dir = 'C:\\Program Files (x86)\\Steam\\steamapps\\common\\Counter-Strike Global Offensive\\game\\csgo'
# 启动区服："perfectworld"（国服 -perfectworld） / "worldwide"（国际服 -worldwide） / ""（不指定）
region = "perfectworld"
netcon_host = "127.0.0.1"
netcon_port = 2121
launch_args = ["-insecure", "-novid", "-sw", "-w", "1920", "-h", "1080", "+developer", "1"]
auto_launch = true
# 当前时间线最后一段停录后退出 CS2，包括已连接的客户端
quit_after_record = true
# v1 默认保留原生 HUD，设为 true 可只留击杀提示 (cl_draw_only_deathnotices 1)
hide_hud = false
# 加载前禁用 Demo 底栏，隐藏观战快捷键
hide_demoui = true
# 回放默认关闭透视红框，观感更贴近实战第一视角
disable_xray = true
# 关闭自动导播，避免镜头抢夺或漂移
disable_autodirector = true
mute_chat = true
# CS2 观战模式：1 = 第一人称主视角 (In-Eye)，3 = 第三人称，4 = 自由视角
spec_mode = 1
# 跳转 tick 时额外提前的缓冲秒数，确保画面/贴图与视角切换稳定后再开录
seek_buffer_sec = 3.0
seek_wait_sec = 2.5
demo_load_wait_sec = 12.0
demo_ready_timeout_sec = 45.0
# 支持占位符: {player_name}, {player_steamid}, {player_accountid}, {player_slot}
spec_command_template = 'spec_player "{player_name}"'
extra_console_commands = []

[recorder]
# 录制后端："native"（默认，Windows 原生 WGC 画面 + WASAPI 进程回环音频直连 FFmpeg，无需 OBS）| "obs"（兼容回退）
backend = "native"
# 可选：自定义 cutcut-capture.exe 路径；留空则自动查找内嵌/仓库内置二进制
capture_exe_path = ""
# 是否捕获鼠标光标（默认 false 禁用）
capture_cursor = false
# 是否隐藏 Windows 11 黄色采集边框（需要 Win11 22000+）
hide_border = true
# 窗口模式 (-sw) 下自动裁剪标题栏/边框，仅保留游戏画面客户区
crop_client_area = true
# 音频采集模式："process_loopback"（仅录 cs2.exe 进程音频，隔离微信/浏览器/音乐）| "none"
audio_mode = "process_loopback"
stop_timeout_sec = 15.0

[obs]
# 仅当 [recorder].backend = "obs" 时生效（兼容回退）
host = "127.0.0.1"
port = 4455
password = ""
timeout_sec = 5.0
post_stop_settle_sec = 1.0
# 可选：指定 OBS 录制输出目录；留空则使用 OBS 当前默认目录
# recording_dir = 'D:\\Play\\Cutcut\\video'

[render]
ffmpeg_path = "ffmpeg"
ffprobe_path = "ffprobe"
# "auto" 会自动检测 RTX 显卡的 h264_nvenc，否则降级到 libx264
# 可选: "auto", "h264_nvenc", "hevc_nvenc", "av1_nvenc", "libx264", "copy"
encoder = "auto"
nvenc_preset = "p6"
cq = 19
crf = 18
audio_codec = "aac"
audio_bitrate = "256k"
fps = 60
# 导出画面比例："16:9"（横屏）| "9:16"（竖屏短视频）| "both"（一键双格式导出）
aspect_ratio = "16:9"
# 9:16 竖屏构图："blur_pad"（完整 16:9 画面居中 + 高斯模糊背景，保留右上角击杀栏）| "crop"（准星居中全屏竖裁）
vertical_layout = "blur_pad"
# 片段间转场秒数，0.0 表示原生硬切；可设 0.25 做轻微音画交叉淡化
crossfade_sec = 0.0
trim_head_sec = 0.0
normalize_audio = false
keep_raw_clips = true

[director]
# AI 导演后端："local"（默认，本地小模型 Ollama/llama-server/LM Studio，无需 agy/codex）| "agy" | "codex" | "manual" | "rule"
provider = "local"
# AI 导演工作模式："deep"（默认，深度精剪）| "fast"（快速纯编排）
mode = "deep"
# 本地 OpenAI 兼容服务地址（Ollama 默认 11434，LM Studio 1234，llama-server 8080）
local_base_url = "http://127.0.0.1:11434/v1"
# 推荐：RTX 5060 8GB 用 "qwen3:8b" / "qwen2.5:7b"；RTX 5070 12GB 可用 "qwen3:14b" / "gemma3:12b"
local_model = "qwen3:8b"
local_api_key = ""
# 选用多模态本地模型（如 qwen2.5vl:7b / gemma3:12b）时设为 true，自动附带关键帧联系表
local_vision = false
local_temperature = 0.2
# 推理结束后自动通知 Ollama 卸载模型（keep_alive=0），立刻释放显存给后续 NVENC 渲染或 CS2
local_unload_after = true
# 可选：若本地未常驻服务，可配置自动按需拉起的 llama-server 命令（用完自动退出）
local_server_cmd = []
# 以下仅当 provider = "agy" 或 "codex" 时生效（兼容回退）
execution_env = "auto"
# 当桥接 WSL2 时优先使用的发行版名称（留空则使用默认 WSL 发行版）
wsl_distro = "Ubuntu-22.04"
agy_model = "gemini-4-neon"
agy_effort = "medium"
codex_model = ""
# 可选：覆盖 Codex 思考深度（"" / "minimal" / "low" / "medium" / "high" / "xhigh"）；fast 模式留空时默认 "medium"
codex_reasoning_effort = ""
timeout_sec = 600
styles_dir = "styles"
# 默认剪辑风格库："native"（原生顺序、无特效）| "imported"（导入参考视频提取的风格）| 或任意新建风格名
default_style = "native"
# 自动记录 (输入特征, AI 导演方案) 到 dataset/，为后续训练本地剪辑小模型攒语料
save_dataset = true
dataset_dir = "dataset"
"""
