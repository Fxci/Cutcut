"""End-to-end offline CLI tests using Typer's CliRunner."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

import cutcut.cli as cli_module
from cutcut.models import TimelinePlan
from tests.fixtures import build_sample_match

runner = CliRunner()


def test_cli_init_and_version(tmp_path: Path) -> None:
    res_ver = runner.invoke(cli_module.app, ["version"])
    assert res_ver.exit_code == 0
    assert "cutcut" in res_ver.stdout

    cfg_path = tmp_path / "cutcut.toml"
    res_init = runner.invoke(cli_module.app, ["init", "--out", str(cfg_path)])
    assert res_init.exit_code == 0
    assert cfg_path.exists()
    assert (tmp_path / "styles" / "native.json").exists()
    assert (tmp_path / "styles" / "imported.json").exists()


def test_cli_doctor_runs_cleanly_offline(tmp_path: Path) -> None:
    cfg_path = tmp_path / "cutcut.toml"
    runner.invoke(cli_module.app, ["init", "--out", str(cfg_path)])
    res = runner.invoke(cli_module.app, ["doctor", "--config", str(cfg_path)])
    assert res.exit_code == 0
    assert "demoparser2" in res.stdout


def test_cli_full_pipeline_dry_run(tmp_path: Path, monkeypatch) -> None:
    demo_file = tmp_path / "mirage.dem"
    demo_file.write_bytes(b"fake")

    sample = build_sample_match()
    sample.demo_path = str(demo_file)
    monkeypatch.setattr(cli_module, "parse_demo", lambda _: sample)

    cfg_path = tmp_path / "cutcut.toml"
    cfg_path.write_text(
        f'workspace_dir = "{tmp_path.as_posix()}/work"\n'
        '[render]\nencoder = "h264_nvenc"\n',
        encoding="utf-8",
    )

    out_mp4 = tmp_path / "work" / "mirage_highlights.mp4"
    res = runner.invoke(
        cli_module.app,
        [
            "run",
            str(demo_file),
            "--player",
            "Fxci",
            "--out",
            str(out_mp4),
            "--dry-run",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 0, res.stdout

    timeline_json = tmp_path / "work" / "mirage" / "timeline.json"
    assert timeline_json.exists()
    plan = TimelinePlan.load_json(timeline_json)
    assert len(plan.clips) == 4
    assert plan.final_output_path == str(out_mp4)

    # Verify inspect works on generated timeline.json
    res_inspect = runner.invoke(cli_module.app, ["inspect", str(timeline_json)])
    assert res_inspect.exit_code == 0
    assert "Fxci" in res_inspect.stdout
