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
from cutcut.composer.ffmpeg import (
    FFmpegComposer,
    aspect_output_path,
    inspect_ffmpeg,
    resolve_aspect_targets,
)
from cutcut.composer.ffmpeg_bootstrap import activate_local_ffmpeg
from cutcut.config import EXAMPLE_TOML, CutcutConfig
from cutcut.demo.detector import detect_highlights
from cutcut.demo.parser import parse_demo
from cutcut.director.audio import analyze_audio, synthesize_click_track_wav
from cutcut.director.bridge import probe_director_runtimes
from cutcut.director.engine import extract_style_blueprint, generate_director_plan
from cutcut.director.local_llm import probe_local_llm
from cutcut.director.models import DirectorPlan, StyleBlueprint
from cutcut.director.producer import (
    DirectorProducer,
    align_plan_to_beats,
    compute_clip_beat_alignments,
)
from cutcut.director.styles import (
    IMPORTED_STYLE_NAME,
    create_style_blueprint,
    delete_style_blueprint,
    ensure_style_library,
    list_styles,
    load_style_blueprint,
    set_default_style_in_config,
)
from cutcut.models import HighlightClip, TimelinePlan, merge_timeline_plans
from cutcut.recorder import create_recorder, inspect_native_capture
from cutcut.recorder.obs import OBSRecorderClient

app = typer.Typer(
    name="cutcut",
    help="CS2 .dem 智能高光解析与原生集锦自动剪辑工具 (CS2 Netcon + OBS + FFmpeg NVENC)",
    no_args_is_help=True,
)
style_app = typer.Typer(
    name="style",
    help="管理多套剪辑风格库（查看、导入参考视频、新建、切换默认风格、删除）。",
    no_args_is_help=True,
)
app.add_typer(style_app, name="style")
console = Console()


def _load_config(config_path: Path | None) -> CutcutConfig:
    try:
        cfg = CutcutConfig.load(config_path)
    except FileNotFoundError as exc:
        console.print(f"[red]配置加载失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    activate_local_ffmpeg(cfg.render)
    return cfg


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
        status = (
            "[green]√[/green][yellow]★[/yellow]"
            if clip.selected and clip.favorite
            else "[green]√[/green]"
            if clip.selected
            else "[dim]×[/dim]"
        )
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
    styles_dir = ensure_style_library(output.parent / "styles", seed_imported=True)
    console.print(f"[green]已生成配置文件:[/green] {output.resolve()}")
    console.print(
        f"[green]已初始化双套风格库:[/green] {styles_dir.resolve()} "
        "(native 原生顺序无特效 / imported 待导入参考视频)"
    )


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

    # 5. Recorder backend (Native WGC+WASAPI by default, or legacy OBS WebSocket)
    if cfg.recorder.backend == "obs":
        obs_ok = False
        obs_detail = ""
        if _check_tcp(cfg.obs.host, cfg.obs.port):
            obs_client = OBSRecorderClient(cfg.obs)
            try:
                obs_client.connect()
                rec_dir = obs_client.get_record_directory()
                obs_ok = True
                obs_detail = f"已连接 {cfg.obs.host}:{cfg.obs.port} (录制目录: {rec_dir})"
                for name, _, targets_cs2 in obs_client.cursor_sources():
                    if targets_cs2:
                        obs_detail += f"\n{name} 已开启捕获光标，非直播时 record 将关闭并保存。"
                    else:
                        obs_detail += f"\n请在 OBS 源「{name}」属性中取消勾选「捕获光标」。"
            except Exception as exc:
                if obs_ok:
                    obs_detail += f"\n无法检查采集源的光标设置: {exc}"
                else:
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
    else:
        native_diag = inspect_native_capture(cfg.recorder)
        table.add_row(
            "原生录屏 (WGC+WASAPI)",
            "[green]OK[/green]" if native_diag.available else "[yellow]MISSING[/yellow]",
            native_diag.detail,
        )

    # 6. Local small-model Director + optional fallback CLIs (agy / codex)
    local_status = probe_local_llm(cfg.director)
    if local_status.online and local_status.model_found:
        local_badge = "[green]OK[/green]"
    elif local_status.online or cfg.director.local_server_cmd:
        local_badge = "[yellow]WARN[/yellow]"
    else:
        local_badge = "[dim]OFFLINE[/dim]"
    table.add_row(
        f"Director (local · {local_status.model})",
        local_badge,
        local_status.detail,
    )

    runtimes = probe_director_runtimes(cfg.director)
    for cli_name in ("agy", "codex"):
        rt = runtimes.get(cli_name)
        if rt is not None:
            table.add_row(f"Director ({cli_name})", "[green]OK[/green]", rt.label)
        else:
            table.add_row(
                f"Director ({cli_name})",
                "[dim]NOT FOUND[/dim]",
                f"可选回退：未在 {cfg.director.execution_env} / WSL2({cfg.director.wsl_distro}) "
                f"中检测到 `{cli_name}`",
            )

    # 7. Multi-style library overview
    styles = list_styles(cfg.director.styles_dir)
    style_summary = ", ".join(
        f"{bp.name}"
        + ("★" if bp.name == cfg.director.default_style else "")
        + ("(待导入)" if bp.status == "pending_import" else "")
        for bp in styles
    )
    table.add_row(
        "风格库",
        f"[green]{len(styles)} 套[/green]",
        f"目录: {Path(cfg.director.styles_dir).resolve()}\n当前可用: {style_summary}",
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
        else cfg.project_work_dir(demo_path.stem) / "timeline.json"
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
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="强制重录已有片段（默认自动跳过已录且未改动区间的片段）",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="离线演练模式：不启动 CS2/OBS，仅生成控制台与录制脚本"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """阶段 2：按 timeline.json 驱动 CS2 自动录制各段高光原片（支持差量续录）。"""
    cfg = _load_config(config)
    if not timeline_path.exists():
        console.print(f"[red]未找到时间轴文件:[/red] {timeline_path}")
        raise typer.Exit(code=1)

    plan = TimelinePlan.load_json(timeline_path)
    if not plan.selected_clips:
        console.print("[yellow]时间轴中没有已启用的高光片段，跳过录制。[/yellow]")
        raise typer.Exit(code=0)

    raw_dir = output_dir if output_dir is not None else cfg.clip_video_dir(plan.demo_path)

    def _on_progress(idx: int, total: int, clip: HighlightClip, stage: str) -> None:
        console.print(f"  [{idx}/{total}] [cyan]{clip.title}[/cyan] -> [bold]{stage}[/bold]")

    def _on_clip_saved(updated: TimelinePlan, _: HighlightClip) -> None:
        updated.save_json(timeline_path)

    recorder = create_recorder(cfg, on_clip_progress=_on_progress)
    try:
        updated_plan = recorder.record_plan(
            plan,
            raw_dir,
            dry_run=dry_run,
            force=force,
            on_clip_saved=None if dry_run else _on_clip_saved,
        )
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


@app.command("merge")
def merge_cmd(
    timeline_paths: Annotated[
        list[Path],
        typer.Argument(
            help="2 个及以上 timeline.json、对局目录或通配符（如 output\\*\\timeline.json）"
        ),
    ],
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="保存合并后的合辑 timeline.json 路径"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """将多局已录制对局的 timeline.json 合并为跨局合辑时间轴（可再进 inspect/direct/render）。"""
    cfg = _load_config(config)
    try:
        merged, resolved = merge_timeline_plans(timeline_paths)
    except Exception as exc:
        console.print(f"[red]合并时间轴失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    target = (
        out
        if out is not None
        else cfg.project_work_dir(merged.demo_path) / "timeline.json"
    )
    saved = merged.save_json(target)
    _render_timeline_table(merged)
    console.print(
        f"[green]已合并 {len(resolved)} 局对局"
        f"（共 {len(merged.selected_clips)} 段已选高光）->[/green] {saved.resolve()}"
    )


@app.command("render")
def render_cmd(
    timeline_paths: Annotated[
        list[Path],
        typer.Argument(help="1 个或多个 timeline.json、对局目录或通配符（传多个自动跨局合并出片）"),
    ],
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
    aspect: Annotated[
        str | None,
        typer.Option("--aspect", help="导出画面比例: 16:9 / 9:16 / both（一键双格式导出）"),
    ] = None,
    vertical_layout: Annotated[
        str | None,
        typer.Option(
            "--vertical-layout",
            help="9:16 竖屏构图: blur_pad（完整画面+模糊背景保留击杀栏）/ crop（准星全屏竖裁）",
        ),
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
    """阶段 3：使用 FFmpeg (NVENC) 精确裁剪并拼接最终原生高光集锦（支持多局合并与双比例导出）。"""
    cfg = _load_config(config)
    render_cfg = cfg.render.model_copy()

    if encoder is not None:
        render_cfg.encoder = encoder  # type: ignore[assignment]
    if crossfade is not None:
        render_cfg.crossfade_sec = crossfade
    if vertical_layout is not None:
        if vertical_layout not in ("blur_pad", "crop"):
            console.print("[red]--vertical-layout 仅支持 blur_pad / crop[/red]")
            raise typer.Exit(code=1)
        render_cfg.vertical_layout = vertical_layout  # type: ignore[assignment]

    try:
        aspect_targets = resolve_aspect_targets(aspect or render_cfg.aspect_ratio)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    try:
        plan, resolved = merge_timeline_plans(timeline_paths)
    except Exception as exc:
        console.print(f"[red]加载/合并时间轴失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    is_multi = len(resolved) > 1
    project_name = plan.demo_path if is_multi else Path(plan.demo_path).stem
    work_dir = cfg.project_work_dir(project_name) if is_multi else resolved[0].parent
    base_mp4 = (
        out
        if out is not None
        else cfg.final_video_path(project_name, "_highlights.mp4")
    )

    composer = FFmpegComposer(render_cfg)
    all_outputs: list[Path] = []
    all_commands: list[list[str]] = []
    try:
        for target_aspect in aspect_targets:
            target_mp4 = aspect_output_path(base_mp4, target_aspect)
            trim_dir = work_dir / ("trimmed_9x16" if target_aspect == "9:16" else "trimmed")
            output_file, commands = composer.compose(
                plan,
                target_mp4,
                work_dir=trim_dir,
                dry_run=dry_run,
                aspect_ratio=target_aspect,
                vertical_layout=render_cfg.vertical_layout,
            )
            all_outputs.append(output_file)
            all_commands.extend(commands)
    except Exception as exc:
        console.print(f"[red]合成导出失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if not is_multi:
        plan.save_json(resolved[0])

    if dry_run:
        console.print(f"[cyan]FFmpeg 演练模式（共 {len(all_commands)} 条命令）:[/cyan]")
        for i, cmd in enumerate(all_commands, start=1):
            console.print(f"  [dim]{i}.[/dim] {' '.join(cmd)}")
    else:
        for output_file in all_outputs:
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
    work_dir = cfg.project_work_dir(demo_path.stem)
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
        output_dir=cfg.clip_video_dir(demo_path.name),
        dry_run=dry_run,
        config=config,
    )

    console.rule("[bold cyan]阶段 3/3 · FFmpeg NVENC 裁剪与原生合成[/bold cyan]")
    render_cmd(
        timeline_paths=[timeline_path],
        out=out or cfg.final_video_path(demo_path.stem, "_highlights.mp4"),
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
            f"Cutcut Studio 控台已启动：[bold cyan]{url}[/bold cyan]\n"
            "- 四步一体化工作台：导入解析 -> 选片录片 -> 风格卡点 -> 压制导出\n"
            "- 按 [bold]Ctrl+C[/bold] 停止服务（如需独立桌面窗口请使用 `uv run cutcut app`）",
            title="Cutcut Studio",
            border_style="cyan",
        )
    )

    if not no_browser:
        threading.Timer(0.8, webbrowser.open, args=[url]).start()

    uvicorn.run(web_app, host=host, port=port, log_level="warning")


@app.command("app")
def app_cmd(
    demo_path: Annotated[
        Path | None,
        typer.Argument(help="可选：启动时自动预选的 .dem 或 .dem.bz2 文件路径"),
    ] = None,
    player: Annotated[
        str | None,
        typer.Option("--player", "-p", help="可选：默认选中的目标玩家昵称或 SteamID"),
    ] = None,
    host: Annotated[
        str,
        typer.Option("--host", help="内部服务监听地址"),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", help="内部服务端口（0 表示自动选空闲端口）"),
    ] = 0,
    width: Annotated[
        int,
        typer.Option("--width", help="窗口初始宽度"),
    ] = 1440,
    height: Annotated[
        int,
        typer.Option("--height", help="窗口初始高度"),
    ] = 920,
    debug: Annotated[
        bool,
        typer.Option("--debug", help="开启 WebView 开发者调试工具"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """以原生桌面窗口模式启动 Cutcut Studio（基于 pywebview / Edge WebView2）。"""
    from cutcut.web.desktop import launch_desktop_app

    cfg = _load_config(config)
    initial_demo = str(demo_path.resolve()) if demo_path is not None else None
    try:
        launch_desktop_app(
            cfg,
            initial_demo=initial_demo,
            initial_player=player,
            host=host,
            port=port,
            width=width,
            height=height,
            debug=debug,
        )
    except RuntimeError as exc:
        console.print(f"[red]桌面窗口启动失败:[/red] {exc}")
        raise typer.Exit(code=1) from None


def _format_ordering(strategy: str) -> str:
    return {
        "chronological": "顺序剪辑",
        "climax_at_drop": "高潮踩Drop",
        "hook_then_build": "钩子递增",
    }.get(strategy, strategy)


def _print_style_panel(blueprint: StyleBlueprint, saved_path: Path | None = None) -> None:
    mode_txt = "特效剪辑" if blueprint.effects_enabled else "原生无特效"
    kind_txt = "内置受保护" if blueprint.builtin else "自定义"
    status_txt = (
        "[green]就绪[/green]"
        if blueprint.status == "ready"
        else "[yellow]待导入参考视频[/yellow]"
    )
    lines = [
        f"名称: [bold cyan]{blueprint.name}[/bold cyan] ({kind_txt}) | 状态: {status_txt}",
        f"画面模式: {mode_txt} | 排序策略: {_format_ordering(blueprint.ordering_strategy)}",
        (
            f"平均镜头: {blueprint.avg_shot_sec:.2f}s | 硬切比例: {blueprint.hard_cut_ratio:.0%} | "
            f"节拍卡点: {'开' if blueprint.beat_sync_enabled else '关'}"
        ),
        f"常用转场: {', '.join(blueprint.preferred_transitions)}",
        (
            f"片头/片尾: {blueprint.intro_duration_sec:.1f}s / "
            f"{blueprint.outro_duration_sec:.1f}s | "
            f"BGM 音量: {blueprint.bgm_volume:.2f} "
            f"(闪避: {'开' if blueprint.duck_on_kills else '关'})"
        ),
        f"说明: {blueprint.description}",
    ]
    if blueprint.editing_notes:
        lines.append("剪辑要领:")
        lines.extend(f"  - {note}" for note in blueprint.editing_notes)
    if blueprint.source_videos:
        lines.append(f"参考视频 ({len(blueprint.source_videos)} 个):")
        lines.extend(f"  - {vp}" for vp in blueprint.source_videos[:8])
        if len(blueprint.source_videos) > 8:
            lines.append(f"  ... 等共 {len(blueprint.source_videos)} 个文件")
    if saved_path is not None:
        lines.append(f"文件路径: {saved_path.resolve()}")

    console.print(Panel("\n".join(lines), title="StyleBlueprint 详情", border_style="cyan"))


def _run_style_import(
    videos: list[Path],
    *,
    name: str,
    provider: str | None,
    out: Path | None,
    use_after: bool,
    config: Path | None,
) -> None:
    cfg = _load_config(config)
    if provider is not None and provider not in ("local", "agy", "codex", "manual"):
        console.print("[red]--provider 仅支持 local / agy / codex / manual[/red]")
        raise typer.Exit(code=1)

    with console.status(f"正在分析参考视频并写入风格 `{name}` ..."):
        try:
            blueprint, saved_path, kit_dir = extract_style_blueprint(
                videos,
                name,
                cfg,
                provider=provider,  # type: ignore[arg-type]
                output_path=out,
            )
        except Exception as exc:
            console.print(f"[red]风格导入/提炼失败:[/red] {exc}")
            raise typer.Exit(code=1) from exc

    _print_style_panel(blueprint, saved_path)
    if use_after and out is None:
        _, cfg_file = set_default_style_in_config(
            blueprint.name,
            config_path=config,
            styles_dir=cfg.director.styles_dir,
        )
        console.print(
            f"[green]已将默认风格切换为:[/green] [bold]{blueprint.name}[/bold] "
            f"({cfg_file.resolve()})"
        )
    if kit_dir is not None:
        console.print(
            f"[cyan]Manual 提示词套件已生成:[/cyan] {kit_dir.resolve()}\n"
            "把 `style_extract_prompt.md` 与参考视频发给 Antigravity / Codex App，"
            f"将返回的 JSON 覆盖保存到 {saved_path.resolve()} 即可。"
        )


@style_app.command("list")
def style_list_cmd(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """列出当前所有剪辑风格库（含默认标记与参考视频导入状态）。"""
    cfg = _load_config(config)
    styles = list_styles(cfg.director.styles_dir)

    table = Table(
        title=f"Cutcut 剪辑风格库 ({Path(cfg.director.styles_dir).resolve()})",
        show_lines=True,
    )
    table.add_column("风格名称", style="bold cyan", no_wrap=True)
    table.add_column("状态", no_wrap=True)
    table.add_column("模式 / 排序", no_wrap=True)
    table.add_column("转场 / 素材")
    table.add_column("说明")

    for bp in styles:
        is_default = bp.name == cfg.director.default_style
        kind_tag = "[dim]内置[/dim]" if bp.builtin else "自定义"
        name_cell = (
            f"{bp.name} [green]★默认[/green]\n{kind_tag}"
            if is_default
            else f"{bp.name}\n{kind_tag}"
        )
        status_cell = (
            "[green]就绪[/green]"
            if bp.status == "ready"
            else "[yellow]待导入视频[/yellow]"
        )
        mode_cell = (
            f"特效剪辑\n{_format_ordering(bp.ordering_strategy)}"
            if bp.effects_enabled
            else f"[green]原生无特效[/green]\n{_format_ordering(bp.ordering_strategy)}"
        )
        trans_cell = f"{', '.join(bp.preferred_transitions)}\n参考视频: {len(bp.source_videos)} 个"
        table.add_row(name_cell, status_cell, mode_cell, trans_cell, bp.description)

    console.print(table)


@style_app.command("show")
def style_show_cmd(
    name: Annotated[str, typer.Argument(help="风格名称（如 native / imported）或 JSON 路径")],
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """查看某套风格库的完整参数与剪辑要领。"""
    cfg = _load_config(config)
    try:
        bp = load_style_blueprint(name, styles_dir=cfg.director.styles_dir)
    except Exception as exc:
        console.print(f"[red]加载风格失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    candidate = Path(cfg.director.styles_dir) / f"{bp.name}.json"
    _print_style_panel(bp, candidate if candidate.exists() else None)


@style_app.command("import")
def style_import_cmd(
    videos: Annotated[
        list[Path],
        typer.Argument(help="1 个或多个参考视频文件、目录路径或通配符（如 references\\*.mp4）"),
    ],
    name: Annotated[
        str,
        typer.Option("--name", "-n", help="目标风格库名称（默认写入 imported，也可填新名称）"),
    ] = IMPORTED_STYLE_NAME,
    provider: Annotated[
        str | None,
        typer.Option("--provider", "-P", help="AI 后端: local / agy / codex / manual"),
    ] = None,
    use: Annotated[
        bool,
        typer.Option("--use", help="导入成功后同时将该风格设为默认风格"),
    ] = False,
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="可选：自定义输出 JSON 路径"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """导入参考集锦视频（支持文件/目录/通配符）并提取风格写入指定风格库。"""
    _run_style_import(videos, name=name, provider=provider, out=out, use_after=use, config=config)


@style_app.command("create")
def style_create_cmd(
    name: Annotated[str, typer.Argument(help="新建自定义风格库名称（如 phonk_fast / cinematic）")],
    base: Annotated[
        str | None,
        typer.Option("--from", help="可选：基于现有风格复制（如 native / imported）"),
    ] = None,
    desc: Annotated[
        str | None,
        typer.Option("--desc", "-d", help="可选：自定义风格说明"),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="若风格已存在则覆盖"),
    ] = False,
    use: Annotated[
        bool,
        typer.Option("--use", help="创建后同时设为默认风格"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """新建一套自定义风格库槽位，便于分类管理多种剪辑风格。"""
    cfg = _load_config(config)
    try:
        bp, saved = create_style_blueprint(
            name,
            styles_dir=cfg.director.styles_dir,
            base_style=base,
            description=desc,
            overwrite=force,
        )
    except Exception as exc:
        console.print(f"[red]创建风格失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    _print_style_panel(bp, saved)
    if use:
        _, cfg_file = set_default_style_in_config(
            bp.name,
            config_path=config,
            styles_dir=cfg.director.styles_dir,
        )
        console.print(f"[green]已切换默认风格为:[/green] {bp.name} ({cfg_file.resolve()})")


@style_app.command("use")
def style_use_cmd(
    name: Annotated[str, typer.Argument(help="要设为默认的风格库名称（如 native / imported）")],
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """将指定风格库设为默认风格（自动写入 cutcut.toml 的 [director].default_style）。"""
    try:
        bp, cfg_file = set_default_style_in_config(name, config_path=config)
    except Exception as exc:
        console.print(f"[red]切换默认风格失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]默认剪辑风格已切换为:[/green] [bold cyan]{bp.name}[/bold cyan] "
        f"({cfg_file.resolve()})"
    )
    if bp.status == "pending_import":
        console.print(
            f"[yellow]提示:[/yellow] `{bp.name}` 尚未导入参考视频，可运行 "
            f"`cutcut style import <视频或目录> --name {bp.name}` 导入。"
        )


@style_app.command("delete")
def style_delete_cmd(
    name: Annotated[str, typer.Argument(help="要删除的自定义风格名称（内置 native 不可删除）")],
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """删除一套自定义风格库（内置 native 受保护无法删除）。"""
    cfg = _load_config(config)
    try:
        deleted = delete_style_blueprint(name, styles_dir=cfg.director.styles_dir)
    except Exception as exc:
        console.print(f"[red]删除风格失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[green]已删除风格库:[/green] {deleted.resolve()}")
    if deleted.stem == cfg.director.default_style:
        console.print(
            "[yellow]提示:[/yellow] 你刚刚删除了当前配置的默认风格，建议运行 "
            "`cutcut style use native` 重新指定默认风格。"
        )


@app.command("style-extract")
def style_extract_cmd(
    videos: Annotated[
        list[Path],
        typer.Argument(help="1 个或多个参考 CS2 集锦视频文件、目录或通配符"),
    ],
    name: Annotated[
        str,
        typer.Option("--name", "-n", help="输出风格配方名称（默认 imported）"),
    ] = IMPORTED_STYLE_NAME,
    provider: Annotated[
        str | None,
        typer.Option("--provider", "-P", help="AI 后端: local / agy / codex / manual"),
    ] = None,
    use: Annotated[
        bool,
        typer.Option("--use", help="提取成功后同时设为默认风格"),
    ] = False,
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="保存 StyleBlueprint JSON 路径"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="cutcut.toml 路径"),
    ] = None,
) -> None:
    """v2A：分析参考 CS2 集锦视频并提炼风格配方（等价于 `cutcut style import`）。"""
    _run_style_import(videos, name=name, provider=provider, out=out, use_after=use, config=config)


@app.command("direct")
def direct_cmd(
    timeline_paths: Annotated[
        list[Path],
        typer.Argument(help="1 个或多个 timeline.json、对局目录或通配符（传多个自动跨局合辑）"),
    ],
    bgm: Annotated[
        Path | None,
        typer.Option("--bgm", "-m", help="可选：背景音乐 .mp3 / .wav 路径（用于节拍卡点与混音）"),
    ] = None,
    style: Annotated[
        str | None,
        typer.Option(
            "--style",
            "-s",
            help="风格库名称或 JSON 路径（如 native / imported，默认读配置）",
        ),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", "-P", help="导演后端: local / agy / codex / manual / rule"),
    ] = None,
    mode: Annotated[
        str | None,
        typer.Option(
            "--mode",
            help="AI 导演工作模式: deep（默认，深度精剪） / fast（快速纯编排）",
        ),
    ] = None,
    timeout: Annotated[
        int | None,
        typer.Option("--timeout", min=15, help="AI CLI 超时秒数（覆盖配置，默认 600s）"),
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
    """v2A：由 AI Director 规划单局或多局合辑的选片、排序、转场与 BGM 卡点。"""
    cfg = _load_config(config)
    if provider is not None and provider not in ("local", "agy", "codex", "manual", "rule"):
        console.print("[red]--provider 仅支持 local / agy / codex / manual / rule[/red]")
        raise typer.Exit(code=1)
    if mode is not None and mode not in ("deep", "fast"):
        console.print("[red]--mode 仅支持 deep / fast[/red]")
        raise typer.Exit(code=1)

    try:
        timeline, resolved = merge_timeline_plans(timeline_paths)
    except Exception as exc:
        console.print(f"[red]加载/合并时间轴失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    is_multi = len(resolved) > 1
    project_name = timeline.demo_path if is_multi else Path(timeline.demo_path).stem
    work_dir = (
        out.parent
        if out is not None
        else (cfg.project_work_dir(project_name) if is_multi else resolved[0].parent)
    )
    if is_multi:
        timeline.save_json(work_dir / "timeline.json")
        console.print(
            f"[cyan]多局合辑模式:[/cyan] 已合并 {len(resolved)} 局对局"
            f"（共 {len(timeline.selected_clips)} 段已选高光）"
        )

    try:
        selected_style = load_style_blueprint(
            style or cfg.director.default_style,
            styles_dir=cfg.director.styles_dir,
        )
    except Exception as exc:
        console.print(f"[red]加载风格失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if selected_style.status == "pending_import":
        console.print(
            f"[yellow]提示:[/yellow] 风格 `{selected_style.name}` 尚未导入参考视频，"
            "当前先使用默认特效参数；可运行 "
            f"`cutcut style import <视频或目录> --name {selected_style.name}` 导入。"
        )
    if not selected_style.effects_enabled and bgm is not None:
        console.print(
            f"[dim]提示: 风格 `{selected_style.name}` 为原生无特效模式，"
            "将自动忽略外置 BGM 与转场。[/dim]"
        )

    active_mode = mode or cfg.director.mode
    with console.status(f"AI Director ({active_mode}) 正在规划镜头顺序、转场与节拍卡点..."):
        try:
            plan, kit_dir = generate_director_plan(
                timeline,
                cfg,
                timeline_path=resolved[0] if not is_multi else work_dir / "timeline.json",
                bgm_path=bgm,
                style_ref=style,
                provider=provider,  # type: ignore[arg-type]
                mode=mode,  # type: ignore[arg-type]
                timeout_sec=timeout,
                work_dir=work_dir,
            )
        except Exception as exc:
            console.print(f"[red]导演编排失败:[/red] {exc}")
            raise typer.Exit(code=1) from exc

    target_json = out if out is not None else cfg.director_plan_path(project_name)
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
            "[green]√[/green]" if c.keep else "[dim]×[/dim]",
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
    snap_beats: Annotated[
        bool,
        typer.Option(
            "--snap-beats",
            help="渲染前重新分析 BGM 鼓点并按 60fps 帧边界自动校准各段入点踩拍",
        ),
    ] = False,
    bgm_shift: Annotated[
        float,
        typer.Option(
            "--bgm-shift",
            help="全局微调 BGM 起播偏移（秒，如 -0.08 或 +0.10）用于快速校准体感卡点",
        ),
    ] = 0.0,
    beat_debug: Annotated[
        bool,
        typer.Option(
            "--beat-debug",
            help="打印逐段踩拍误差表，并在预览成片中混入节拍器滴答声以核验鼓点与击杀对齐",
        ),
    ] = False,
    aspect: Annotated[
        str | None,
        typer.Option("--aspect", help="导出画面比例: 16:9 / 9:16 / both（一键双格式导出）"),
    ] = None,
    vertical_layout: Annotated[
        str | None,
        typer.Option(
            "--vertical-layout",
            help="9:16 竖屏构图: blur_pad（完整画面+模糊背景保留击杀栏）/ crop（准星全屏竖裁）",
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
    """v2A/v2C：按 director_plan.json 渲染 16:9 / 9:16 或双格式最终集锦大片。"""
    cfg = _load_config(config)
    render_cfg = cfg.render.model_copy()
    if encoder is not None:
        render_cfg.encoder = encoder  # type: ignore[assignment]
    if vertical_layout is not None:
        if vertical_layout not in ("blur_pad", "crop"):
            console.print("[red]--vertical-layout 仅支持 blur_pad / crop[/red]")
            raise typer.Exit(code=1)
        render_cfg.vertical_layout = vertical_layout  # type: ignore[assignment]

    try:
        aspect_targets = resolve_aspect_targets(aspect or render_cfg.aspect_ratio)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    if not director_plan_path.exists():
        console.print(f"[red]未找到导演方案文件:[/red] {director_plan_path}")
        raise typer.Exit(code=1)

    plan = DirectorPlan.load_json(director_plan_path)
    if bgm_shift != 0.0:
        plan.bgm_start_offset_sec = round(max(0.0, plan.bgm_start_offset_sec + bgm_shift), 3)

    fps = render_cfg.fps or 60
    project_name = Path(plan.demo_path).stem
    out_root = Path(cfg.output_dir).resolve()
    plan_parent = director_plan_path.resolve().parent
    inferred_subdir = (
        plan_parent.name if plan_parent != out_root and plan_parent.parent == out_root else None
    )
    tl_parent = (
        Path(plan.timeline_path).resolve().parent
        if plan.timeline_path and Path(plan.timeline_path).exists()
        else None
    )
    stage_name = f"director_stage_{inferred_subdir}" if inferred_subdir else "director_stage"
    if tl_parent is not None and tl_parent != out_root and tl_parent.parent != out_root:
        work_dir = tl_parent / stage_name
    else:
        work_dir = cfg.project_work_dir(project_name) / stage_name
    bgm_analysis = None
    if (snap_beats or beat_debug) and plan.bgm_path and plan.bgm_volume > 0.0:
        bgm_file = Path(plan.bgm_path)
        if bgm_file.exists():
            try:
                bgm_analysis = analyze_audio(bgm_file, ffmpeg_path=render_cfg.ffmpeg_path)
            except Exception as exc:
                if snap_beats:
                    console.print(f"[red]BGM 节拍分析失败:[/red] {exc}")
                    raise typer.Exit(code=1) from exc
                console.print(f"[yellow]提示: 无法解码 BGM 生成节拍器音轨 ({exc})[/yellow]")

    alignments = (
        align_plan_to_beats(
            plan,
            bgm_analysis.beats_sec,
            fps=fps,
            strong_beats_sec=bgm_analysis.strong_beats_sec,
        )
        if snap_beats and bgm_analysis is not None and bgm_analysis.beats_sec
        else compute_clip_beat_alignments(
            plan,
            fps=fps,
            beats_sec=bgm_analysis.beats_sec if bgm_analysis is not None else None,
        )
    )

    if snap_beats or beat_debug:
        if bgm_analysis is not None:
            console.print(
                f"[cyan]BGM 节拍分析:[/cyan] BPM={bgm_analysis.bpm} · "
                f"节拍数={len(bgm_analysis.beats_sec)} · "
                f"重拍数={len(bgm_analysis.strong_beats_sec)} · "
                f"Drop={bgm_analysis.drop_sec}s · "
                f"起播偏移={plan.bgm_start_offset_sec:.3f}s"
            )
        beat_table = Table(title=f"逐段卡点对齐诊断（{fps}fps 帧边界）")
        beat_table.add_column("片段", style="bold")
        beat_table.add_column("成片起点", justify="right")
        beat_table.add_column("首杀BGM(s)", justify="right", style="cyan")
        beat_table.add_column("目标/近拍(s)", justify="right", style="yellow")
        beat_table.add_column("微调(s)", justify="right")
        beat_table.add_column("误差(ms)", justify="right")
        for row in alignments:
            ref_beat = (
                row.target_beat_sec if row.target_beat_sec is not None else row.nearest_beat_sec
            )
            err_txt = "-" if row.error_ms is None else f"{row.error_ms:+.1f}"
            if row.error_ms is not None and abs(row.error_ms) <= 25.0:
                err_txt = f"[green]{err_txt}[/green]"
            elif row.error_ms is not None:
                err_txt = f"[yellow]{err_txt}[/yellow]"
            beat_table.add_row(
                row.clip_id,
                f"{row.start_sec:.3f}s",
                "-" if row.kill_bgm_sec is None else f"{row.kill_bgm_sec:.3f}",
                "-" if ref_beat is None else f"{ref_beat:.3f}",
                f"{row.applied_shift_sec:+.3f}" if row.applied_shift_sec else "-",
                err_txt,
            )
        console.print(beat_table)

    click_wav: Path | None = None
    if beat_debug and bgm_analysis is not None and bgm_analysis.beats_sec:
        est_total = (
            (alignments[-1].start_sec + alignments[-1].output_duration_sec if alignments else 0.0)
            + (plan.outro.duration_sec if plan.outro.enabled else 0.0)
            + 2.0
        )
        click_wav = synthesize_click_track_wav(
            work_dir / "beat_debug_clicks.wav",
            duration_sec=max(1.0, est_total),
            beats_sec=bgm_analysis.beats_sec,
            strong_beats_sec=bgm_analysis.strong_beats_sec,
            offset_sec=plan.bgm_start_offset_sec,
        )

    suffix = "_beat_debug.mp4" if beat_debug else "_fragmovie.mp4"
    base_mp4 = (
        out
        if out is not None
        else cfg.final_video_path(project_name, suffix, subdir=inferred_subdir)
    )

    all_outputs: list[Path] = []
    all_commands: list[list[str]] = []
    try:
        for target_aspect in aspect_targets:
            target_mp4 = aspect_output_path(base_mp4, target_aspect)
            stage_dir = (
                work_dir.with_name(f"{work_dir.name}_9x16")
                if target_aspect == "9:16"
                else work_dir
            )
            producer = DirectorProducer(
                render_cfg,
                aspect_ratio=target_aspect,
                vertical_layout=render_cfg.vertical_layout,
            )
            output_file, commands = producer.produce(
                plan,
                target_mp4,
                work_dir=stage_dir,
                dry_run=dry_run,
                click_track_path=click_wav,
            )
            all_outputs.append(output_file)
            all_commands.extend(commands)
    except Exception as exc:
        console.print(f"[red]大片渲染失败:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    # Avoid mutating director_plan.json during --beat-debug / --bgm-shift preview trials
    if not beat_debug and bgm_shift == 0.0:
        plan.save_json(director_plan_path)
    if dry_run:
        console.print(f"[cyan]大片渲染演练（共 {len(all_commands)} 条 FFmpeg 命令）:[/cyan]")
        for i, cmd in enumerate(all_commands, start=1):
            console.print(f"  [dim]{i}.[/dim] {' '.join(cmd)}")
    else:
        for output_file in all_outputs:
            console.print(f"[green]大片渲染完成:[/green] {output_file.resolve()}")


if __name__ == "__main__":
    app()
