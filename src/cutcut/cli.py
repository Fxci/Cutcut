"""Cutcut CLI - CS2 .dem highlight detector and automated native clip compiler."""

from __future__ import annotations

import socket
import threading
import webbrowser
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from cutcut import __version__
from cutcut.composer.ffmpeg import FFmpegComposer, inspect_ffmpeg
from cutcut.config import EXAMPLE_TOML, CutcutConfig
from cutcut.demo.detector import detect_highlights
from cutcut.demo.parser import parse_demo
from cutcut.director.bridge import probe_director_runtimes
from cutcut.director.engine import extract_style_blueprint, generate_director_plan
from cutcut.director.models import DirectorPlan
from cutcut.director.producer import DirectorProducer
from cutcut.models import HighlightClip, TimelinePlan
from cutcut.recorder.cs2_obs import CS2OBSRecorder
from cutcut.recorder.obs import OBSRecorderClient

app = typer.Typer(
    name="cutcut",
    help="CS2 .dem 智能高光解析与原生集锦自动剪辑工具 (CS2 Netcon + OBS + FFmpeg NVENC)",
    no_args_is_help=True,
)
console = Console()


def _load_config(config_path: Path | None) -> CutcutConfig:
    try:
        return CutcutConfig.load(config_path)
    except FileNotFoundError as exc:
        console.print(f"[red]配置加载失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc


def _render_timeline_table(plan: TimelinePlan, *, show_markers: bool = False) -> None:
    title = (
        f"CS2 高光时间轴 | 地图: {plan.map_name} | "
        f"共 {len(plan.selected_clips)}/{len(plan.clips)} 段已选中 | "
        f"总时长: {plan.total_selected_duration_sec:.1f}s"
    )
    table = Table(title=title, show_lines=show_markers)
    table.add_column("#", justify="right", style="cyan", no_wrap=True)
    table.add_column("启用", justify="center", no_wrap=True)
    table.add_column("回合", justify="center", no_wrap=True)
    table.add_column("玩家", style="bold")
    table.add_column("标签", style="magenta")
    table.add_column("评分", justify="right", style="yellow")
    table.add_column("时长", justify="right", style="green")
    table.add_column("Tick 区间", style="dim")
    if show_markers:
        table.add_column("击杀偏移 (s)")

    for idx, clip in enumerate(plan.clips, start=1):
        status = "[green]✓[/green]" if clip.selected else "[dim]✗[/dim]"
        row = [
            str(idx),
            status,
            f"R{clip.round_num:02d}",
            clip.player_name,
            " ".join(clip.tags),
            f"{clip.score:.1f}",
            f"{clip.duration_sec:.1f}s",
            f"{clip.start_tick}..{clip.end_tick}",
        ]
        if show_markers:
            offsets = ", ".join(
                f"{m.offset_sec:.2f}s({m.weapon}{'*' if m.headshot else ''})"
                for m in clip.kill_markers
            )
            row.append(offsets)
        table.add_row(*row)

    console.print(table)


def _check_tcp(host: str, port: int, timeout: float = 0.5) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


@app.command("version")
def version_cmd() -> None:
    """显示 Cutcut 版本号。"""
    console.print(f"cutcut {__version__}")


@app.command("init")
def init_cmd(
    output: Annotated[
        Path,
        typer.Option("--out", "-o", help="生成的配置文件路径"),
    ] = Path("cutcut.toml"),
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="若文件已存在则覆盖"),
    ] = False,
) -> None:
    """在当前目录生成默认配置文件 cutcut.toml。"""
    if output.exists() and not force:
        console.print(f"[yellow]配置文件已存在:[/yellow] {output}（如需覆盖请加 --force）")
        raise typer.Exit(code=1)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(EXAMPLE_TOML, encoding="utf-8")
    console.print(f"[green]已生成配置文件:[/green] {output.resolve()}")


@app.command("doctor")
def doctor_cmd(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """检查本机依赖环境（demoparser2、FFmpeg/NVENC、CS2 路径、OBS WebSocket）。"""
    cfg = _load_config(config)
    table = Table(title="Cutcut 运行环境体检", show_lines=True)
    table.add_column("检查项", style="bold")
    table.add_column("状态", no_wrap=True)
    table.add_column("详情 / 建议")

    # 1. demoparser2
    try:
        import demoparser2  # noqa: F401

        table.add_row("demoparser2", "[green]OK[/green]", "CS2 .dem 解析库已就绪")
    except Exception as exc:
        table.add_row("demoparser2", "[red]MISSING[/red]", str(exc))

    # 2. FFmpeg & NVENC
    ff = inspect_ffmpeg(cfg.render.ffmpeg_path)
    if ff.available:
        enc_str = ", ".join(ff.encoders) if ff.encoders else "未检测到常见编码器"
        status = "[green]OK (NVENC)[/green]" if ff.has_nvenc else "[yellow]CPU ONLY[/yellow]"
        table.add_row("FFmpeg", status, f"{ff.ffmpeg_path}\n可用编码器: {enc_str}")
    else:
        table.add_row(
            "FFmpeg",
            "[red]MISSING[/red]",
            "未在 PATH 中找到 ffmpeg。可运行: winget install Gyan.FFmpeg",
        )

    # 3. CS2 executable & csgo dir
    cs2_exe = Path(cfg.cs2.exe_path)
    csgo_dir = Path(cfg.cs2.csgo_dir)
    if cs2_exe.exists() and csgo_dir.exists():
        table.add_row("CS2 客户端", "[green]OK[/green]", str(cs2_exe))
    else:
        table.add_row(
            "CS2 客户端",
            "[yellow]NOT FOUND[/yellow]",
            f"未找到 {cs2_exe}\n安装 CS2 后在 cutcut.toml 的 \\[cs2] 中配置实际路径",
        )

    # 4. CS2 Netcon live check
    if _check_tcp(cfg.cs2.netcon_host, cfg.cs2.netcon_port):
        table.add_row(
            "CS2 Netcon",
            "[green]ONLINE[/green]",
            f"{cfg.cs2.netcon_host}:{cfg.cs2.netcon_port} 已监听",
        )
    else:
        table.add_row(
            "CS2 Netcon",
            "[dim]OFFLINE[/dim]",
            f"{cfg.cs2.netcon_host}:{cfg.cs2.netcon_port} 未启动（运行 record 时会自动拉起 CS2）",
        )

    # 5. OBS WebSocket v5
    obs_ok = False
    obs_detail = ""
    if _check_tcp(cfg.obs.host, cfg.obs.port):
        obs_client = OBSRecorderClient(cfg.obs)
        try:
            obs_client.connect()
            rec_dir = obs_client.get_record_directory()
            obs_ok = True
            obs_detail = f"已连接 {cfg.obs.host}:{cfg.obs.port} (录制目录: {rec_dir})"
        except Exception as exc:
            obs_detail = f"端口已开放但鉴权/握手失败: {exc}"
        finally:
            obs_client.close()
    else:
        obs_detail = (
            f"未检测到 OBS WebSocket ({cfg.obs.host}:{cfg.obs.port})。"
            "打开 OBS -> 工具 -> WebSocket 服务器设置 -> 勾选开启。"
        )

    table.add_row(
        "OBS WebSocket",
        "[green]ONLINE[/green]" if obs_ok else "[yellow]OFFLINE[/yellow]",
        obs_detail,
    )

    # 6. AI Director CLIs (Windows Native or WSL2 bridge)
    runtimes = probe_director_runtimes(cfg.director)
    for cli_name in ("agy", "codex"):
        rt = runtimes.get(cli_name)
        if rt is not None:
            table.add_row(f"Director ({cli_name})", "[green]OK[/green]", rt.label)
        else:
            table.add_row(
                f"Director ({cli_name})",
                "[dim]NOT FOUND[/dim]",
                f"未在 {cfg.director.execution_env} / WSL2({cfg.director.wsl_distro}) "
                f"中检测到 `{cli_name}`",
            )

    console.print(table)


@app.command("analyze")
def analyze_cmd(
    demo_path: Annotated[Path, typer.Argument(help="CS2 .dem 文件路径")],
    player: Annotated[
        list[str] | None,
        typer.Option("--player", "-p", help="目标玩家 SteamID 或昵称关键词（可多次传入）"),
    ] = None,
    min_kills: Annotated[
        int | None,
        typer.Option("--min-kills", "-k", help="单局最少击杀数（覆盖配置文件）"),
    ] = None,
    include_clutches: Annotated[
        bool | None,
        typer.Option("--clutches/--no-clutches", help="是否包含 1vN 残局获胜"),
    ] = None,
    fast_2k: Annotated[
        bool | None,
        typer.Option("--fast-2k/--no-fast-2k", help="是否包含极速双杀"),
    ] = None,
    sort_by: Annotated[
        str | None,
        typer.Option("--sort", help="排序方式: chronological 或 score"),
    ] = None,
    max_clips: Annotated[
        int | None,
        typer.Option("--max-clips", help="最多保留的高光片段数"),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="输出 timeline.json 路径"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
    show_markers: Annotated[
        bool,
        typer.Option("--markers", help="在表格中展示每一杀的精确秒级偏移"),
    ] = False,
) -> None:
    """阶段 1：解析 .dem 文件，检测高光并生成 timeline.json。"""
    cfg = _load_config(config)
    rules = cfg.highlight.model_copy()

    if min_kills is not None:
        rules.min_kills_per_round = min_kills
    if include_clutches is not None:
        rules.include_clutches = include_clutches
    if fast_2k is not None:
        rules.include_fast_2k = fast_2k
    if sort_by is not None:
        if sort_by not in ("chronological", "score"):
            console.print("[red]--sort 仅支持 chronological 或 score[/red]")
            raise typer.Exit(code=1)
        rules.sort_by = sort_by  # type: ignore[assignment]
    if max_clips is not None:
        rules.max_clips = max_clips

    with console.status(f"正在解析 CS2 Demo: {demo_path.name} ..."):
        try:
            match = parse_demo(demo_path)
        except Exception as exc:
            console.print(f"[red]Demo 解析失败:[/red] {exc}")
            raise typer.Exit(code=1) from exc

    plan = detect_highlights(match, rules=rules, players_filter=player)

    target_json = (
        out
        if out is not None
        else Path(cfg.workspace_dir) / demo_path.stem / "timeline.json"
    )
    saved = plan.save_json(target_json)

    if not plan.clips:
        console.print(
            Panel(
                f"未在 [bold]{demo_path.name}[/bold] 中找到满足条件的高光片段。\n"
                "提示：可尝试调低 `--min-kills 2` 或去掉 `--player` 先查看全场高光。",
                title="解析完成（0 片段）",
                border_style="yellow",
            )
        )
    else:
        _render_timeline_table(plan, show_markers=show_markers)

    console.print(f"[green]已保存时间轴计划:[/green] {saved.resolve()}")


@app.command("inspect")
def inspect_cmd(
    timeline_path: Annotated[Path, typer.Argument(help="timeline.json 文件路径")],
    markers: Annotated[
        bool,
        typer.Option("--markers/--no-markers", help="显示每一杀的精确偏移时间"),
    ] = True,
) -> None:
    """查看已有 timeline.json 中的高光片段清单与击杀锚点。"""
    if not timeline_path.exists():
        console.print(f"[red]文件不存在:[/red] {timeline_path}")
        raise typer.Exit(code=1)
    plan = TimelinePlan.load_json(timeline_path)
    _render_timeline_table(plan, show_markers=markers)


@app.command("record")
def record_cmd(
    timeline_path: Annotated[Path, typer.Argument(help="timeline.json 文件路径")],
    output_dir: Annotated[
        Path | None,
        typer.Option("--output-dir", "-d", help="原始片段保存目录"),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="离线演练模式：不启动 CS2/OBS，仅生成控制台与录制脚本"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """阶段 2：按 timeline.json 驱动 CS2 + OBS 自动录制各段高光原片。"""
    cfg = _load_config(config)
    if not timeline_path.exists():
        console.print(f"[red]未找到时间轴文件:[/red] {timeline_path}")
        raise typer.Exit(code=1)

    plan = TimelinePlan.load_json(timeline_path)
    if not plan.selected_clips:
        console.print("[yellow]时间轴中没有已启用的高光片段，跳过录制。[/yellow]")
        raise typer.Exit(code=0)

    raw_dir = output_dir if output_dir is not None else timeline_path.parent / "raw_clips"

    def _on_progress(idx: int, total: int, clip: HighlightClip, stage: str) -> None:
        console.print(f"  [{idx}/{total}] [cyan]{clip.title}[/cyan] -> [bold]{stage}[/bold]")

    recorder = CS2OBSRecorder(cfg.cs2, cfg.obs, on_clip_progress=_on_progress)
    try:
        updated_plan = recorder.record_plan(plan, raw_dir, dry_run=dry_run)
    except Exception as exc:
        console.print(f"[red]录制阶段失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    updated_plan.save_json(timeline_path)
    if dry_run:
        console.print(
            f"[green]离线演练完成！[/green] 已生成录制指令清单: "
            f"{(raw_dir / 'recording_dry_run.txt').resolve()}"
        )
    else:
        console.print(f"[green]全部 {len(updated_plan.selected_clips)} 段原片录制完成！[/green]")


@app.command("render")
def render_cmd(
    timeline_path: Annotated[Path, typer.Argument(help="timeline.json 文件路径")],
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="最终集锦 MP4 输出路径"),
    ] = None,
    encoder: Annotated[
        str | None,
        typer.Option(
            "--encoder",
            "-e",
            help="覆盖编码器: auto / h264_nvenc / hevc_nvenc / av1_nvenc / libx264 / copy",
        ),
    ] = None,
    crossfade: Annotated[
        float | None,
        typer.Option("--crossfade", help="片段间交叉淡化秒数（默认 0.0 原生硬切）"),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="仅打印计划执行的 FFmpeg 命令，不实际渲染"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """阶段 3：使用 FFmpeg (NVENC) 精确裁剪并拼接最终原生高光集锦。"""
    cfg = _load_config(config)
    render_cfg = cfg.render.model_copy()

    if encoder is not None:
        render_cfg.encoder = encoder  # type: ignore[assignment]
    if crossfade is not None:
        render_cfg.crossfade_sec = crossfade

    if not timeline_path.exists():
        console.print(f"[red]未找到时间轴文件:[/red] {timeline_path}")
        raise typer.Exit(code=1)

    plan = TimelinePlan.load_json(timeline_path)
    final_mp4 = (
        out
        if out is not None
        else timeline_path.parent / f"{Path(plan.demo_path).stem}_highlights.mp4"
    )

    composer = FFmpegComposer(render_cfg)
    try:
        output_file, commands = composer.compose(
            plan,
            final_mp4,
            work_dir=timeline_path.parent / "trimmed",
            dry_run=dry_run,
        )
    except Exception as exc:
        console.print(f"[red]合成导出失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    plan.save_json(timeline_path)

    if dry_run:
        console.print(f"[cyan]FFmpeg 演练模式（共 {len(commands)} 条命令）:[/cyan]")
        for i, cmd in enumerate(commands, start=1):
            console.print(f"  [dim]{i}.[/dim] {' '.join(cmd)}")
    else:
        console.print(f"[green]高光集锦导出成功:[/green] {output_file.resolve()}")


@app.command("run")
def run_cmd(
    demo_path: Annotated[Path, typer.Argument(help="CS2 .dem 文件路径")],
    player: Annotated[
        list[str] | None,
        typer.Option("--player", "-p", help="目标玩家 SteamID 或昵称关键词（可多次传入）"),
    ] = None,
    min_kills: Annotated[
        int | None,
        typer.Option("--min-kills", "-k", help="单局最少击杀数"),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="最终集锦 MP4 输出路径"),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="全流程离线演练（不调用 CS2 / OBS / FFmpeg）"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """一键全流程：解析 .dem -> 驱动 CS2+OBS 录制 -> FFmpeg NVENC 导出原生集锦。"""
    cfg = _load_config(config)
    work_dir = Path(cfg.workspace_dir) / demo_path.stem
    timeline_path = work_dir / "timeline.json"

    console.rule("[bold cyan]阶段 1/3 · 解析 Demo 与高光检测[/bold cyan]")
    analyze_cmd(
        demo_path=demo_path,
        player=player,
        min_kills=min_kills,
        include_clutches=None,
        fast_2k=None,
        sort_by=None,
        max_clips=None,
        out=timeline_path,
        config=config,
        show_markers=True,
    )

    plan = TimelinePlan.load_json(timeline_path)
    if not plan.selected_clips:
        raise typer.Exit(code=0)

    console.rule("[bold cyan]阶段 2/3 · CS2 + OBS 自动录制原片[/bold cyan]")
    record_cmd(
        timeline_path=timeline_path,
        output_dir=work_dir / "raw_clips",
        dry_run=dry_run,
        config=config,
    )

    console.rule("[bold cyan]阶段 3/3 · FFmpeg NVENC 裁剪与原生合成[/bold cyan]")
    render_cmd(
        timeline_path=timeline_path,
        out=out or (work_dir / f"{demo_path.stem}_highlights.mp4"),
        encoder=None,
        crossfade=None,
        dry_run=dry_run,
        config=config,
    )


@app.command("ui")
def ui_cmd(
    demo_path: Annotated[
        Path | None,
        typer.Argument(help="可选：启动时自动加载的 .dem 或 .dem.bz2 文件路径"),
    ] = None,
    player: Annotated[
        str | None,
        typer.Option("--player", "-p", help="可选：默认选中的目标玩家昵称或 SteamID"),
    ] = None,
    host: Annotated[
        str,
        typer.Option("--host", help="监听地址"),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", help="监听端口"),
    ] = 8765,
    no_browser: Annotated[
        bool,
        typer.Option("--no-browser", help="启动后不自动打开系统浏览器"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """启动本地可视化高光时间轴 Web 界面（含击杀/死亡打点与手动选段）。"""
    import uvicorn

    from cutcut.web.app import create_app

    cfg = _load_config(config)
    initial_demo = str(demo_path.resolve()) if demo_path is not None else None
    web_app = create_app(cfg, initial_demo=initial_demo, initial_player=player)
    url = f"http://{host}:{port}"

    console.print(
        Panel(
            f"Cutcut 可视化时间轴已启动：[bold cyan]{url}[/bold cyan]\n"
            "• 默认展示系统推荐高光，同时标出目标玩家整局所有击杀与死亡时间点\n"
            "• 按 [bold]Ctrl+C[/bold] 停止服务",
            title="Cutcut Timeline Studio",
            border_style="cyan",
        )
    )

    if not no_browser:
        threading.Timer(0.8, webbrowser.open, args=[url]).start()

    uvicorn.run(web_app, host=host, port=port, log_level="warning")


@app.command("style-extract")
def style_extract_cmd(
    videos: Annotated[
        list[Path],
        typer.Argument(help="1 个或多个优秀参考 CS2 集锦 .mp4 文件路径"),
    ],
    name: Annotated[
        str,
        typer.Option("--name", "-n", help="输出风格配方名称（如 virre / phonk_fast）"),
    ] = "custom_style",
    provider: Annotated[
        str | None,
        typer.Option("--provider", "-P", help="AI 后端: agy / codex / manual"),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="保存 StyleBlueprint JSON 路径"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """v2A：分析参考 CS2 集锦视频并提炼可复用的风格配方 StyleBlueprint。"""
    cfg = _load_config(config)
    if provider is not None and provider not in ("agy", "codex", "manual"):
        console.print("[red]--provider 仅支持 agy / codex / manual[/red]")
        raise typer.Exit(code=1)

    with console.status(f"正在分析 {len(videos)} 个参考视频并提炼风格 `{name}` ..."):
        try:
            blueprint, saved_path, kit_dir = extract_style_blueprint(
                videos,
                name,
                cfg,
                provider=provider,  # type: ignore[arg-type]
                output_path=out,
            )
        except Exception as exc:
            console.print(f"[red]风格提炼失败:[/red] {exc}")
            raise typer.Exit(code=1) from exc

    console.print(
        Panel(
            f"风格名称: [bold cyan]{blueprint.name}[/bold cyan]\n"
            f"平均镜头: {blueprint.avg_shot_sec:.2f}s | 硬切比例: {blueprint.hard_cut_ratio:.0%} | "
            f"叙事策略: {blueprint.ordering_strategy}\n"
            f"常用转场: {', '.join(blueprint.preferred_transitions)}\n"
            f"保存路径: {saved_path.resolve()}",
            title="StyleBlueprint 已生成",
            border_style="green",
        )
    )
    if kit_dir is not None:
        console.print(
            f"[cyan]Manual 提示词套件已生成:[/cyan] {kit_dir.resolve()}\n"
            "把 `style_extract_prompt.md` 与参考视频发给 Antigravity / Codex App，"
            "将返回的 JSON 覆盖保存即可。"
        )


@app.command("direct")
def direct_cmd(
    timeline_path: Annotated[Path, typer.Argument(help="timeline.json 文件路径")],
    bgm: Annotated[
        Path | None,
        typer.Option("--bgm", "-m", help="可选：背景音乐 .mp3 / .wav 路径（用于节拍卡点与混音）"),
    ] = None,
    style: Annotated[
        str | None,
        typer.Option("--style", "-s", help="风格配方名称或 JSON 路径（默认 default_fragmovie）"),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", "-P", help="导演后端: agy / codex / manual / rule"),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="输出 director_plan.json 路径"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """v2A：由 AI Director 规划选片、排序、片头片尾、转场与 BGM 卡点，生成 director_plan.json。"""
    cfg = _load_config(config)
    if not timeline_path.exists():
        console.print(f"[red]未找到时间轴文件:[/red] {timeline_path}")
        raise typer.Exit(code=1)
    if provider is not None and provider not in ("agy", "codex", "manual", "rule"):
        console.print("[red]--provider 仅支持 agy / codex / manual / rule[/red]")
        raise typer.Exit(code=1)

    timeline = TimelinePlan.load_json(timeline_path)
    with console.status("AI Director 正在规划镜头顺序、转场与节拍卡点..."):
        try:
            plan, kit_dir = generate_director_plan(
                timeline,
                cfg,
                timeline_path=timeline_path,
                bgm_path=bgm,
                style_ref=style,
                provider=provider,  # type: ignore[arg-type]
                work_dir=timeline_path.parent,
            )
        except Exception as exc:
            console.print(f"[red]导演编排失败:[/red] {exc}")
            raise typer.Exit(code=1) from exc

    target_json = out if out is not None else timeline_path.parent / "director_plan.json"
    saved = plan.save_json(target_json)

    table = Table(title=f"AI Director 分镜方案 ({plan.provider} · 风格: {plan.style_name})")
    table.add_column("顺序", justify="right", style="cyan")
    table.add_column("保留", justify="center")
    table.add_column("片段", style="bold")
    table.add_column("时长", justify="right", style="green")
    table.add_column("踩拍(s)", justify="right", style="yellow")
    table.add_column("后接转场", style="magenta")
    for c in sorted(plan.clips, key=lambda x: x.order_index):
        beat_txt = f"{c.target_beat_sec:.2f}" if c.target_beat_sec is not None else "-"
        table.add_row(
            str(c.order_index + 1),
            "[green]✓[/green]" if c.keep else "[dim]✗[/dim]",
            c.title or c.clip_id,
            f"{c.duration_sec:.1f}s",
            beat_txt,
            f"{c.transition_after} ({c.transition_duration_sec:.2f}s)"
            if c.transition_after != "hard_cut"
            else "hard_cut",
        )
    console.print(table)
    if plan.reasoning_summary:
        console.print(f"[dim]导演说明: {plan.reasoning_summary}[/dim]")
    console.print(f"[green]已保存导演方案:[/green] {saved.resolve()}")
    if kit_dir is not None:
        console.print(
            f"[cyan]Manual 提示词套件已写入:[/cyan] {kit_dir.resolve()}\n"
            "可将 `director_prompt.md`（与同目录九宫格图）发给 Antigravity/Codex App 获取定制方案。"
        )


@app.command("produce")
def produce_cmd(
    director_plan_path: Annotated[Path, typer.Argument(help="director_plan.json 文件路径")],
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="最终成片 MP4 输出路径"),
    ] = None,
    encoder: Annotated[
        str | None,
        typer.Option(
            "--encoder",
            "-e",
            help="覆盖编码器: auto / h264_nvenc / hevc_nvenc / libx264",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="仅生成片头片尾卡片并预览 FFmpeg 命令，不实际压制"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """v2A：按 director_plan.json 渲染带片头片尾、转场与 BGM 混音的最终集锦大片。"""
    cfg = _load_config(config)
    render_cfg = cfg.render.model_copy()
    if encoder is not None:
        render_cfg.encoder = encoder  # type: ignore[assignment]

    if not director_plan_path.exists():
        console.print(f"[red]未找到导演方案文件:[/red] {director_plan_path}")
        raise typer.Exit(code=1)

    plan = DirectorPlan.load_json(director_plan_path)
    final_mp4 = (
        out
        if out is not None
        else director_plan_path.parent / f"{Path(plan.demo_path).stem}_fragmovie.mp4"
    )

    producer = DirectorProducer(render_cfg)
    try:
        output_file, commands = producer.produce(
            plan,
            final_mp4,
            work_dir=director_plan_path.parent / "director_stage",
            dry_run=dry_run,
        )
    except Exception as exc:
        console.print(f"[red]大片渲染失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    plan.save_json(director_plan_path)
    if dry_run:
        console.print(f"[cyan]大片渲染演练（共 {len(commands)} 条 FFmpeg 命令）:[/cyan]")
        for i, cmd in enumerate(commands, start=1):
            console.print(f"  [dim]{i}.[/dim] {' '.join(cmd)}")
    else:
        console.print(f"[green]大片渲染完成:[/green] {output_file.resolve()}")


if __name__ == "__main__":
    app()
