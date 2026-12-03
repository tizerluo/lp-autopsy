"""Tests for the unified `lpbot` CLI entrypoint (`lpbot.cli`)."""
from __future__ import annotations

import yaml

from lpbot import cli


def test_cli_help_and_version(capsys):
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    for cmd in ("init-config", "run", "once", "status", "report", "owner", "observe",
                "scan", "scan-v4", "live", "wallet", "dashboard", "notify", "mcp"):
        assert cmd in out

    assert cli.main(["--version"]) == 0
    assert "0.2.0" in capsys.readouterr().out


def test_cli_live_and_notify_help(capsys):
    assert cli.main(["live", "--help"]) == 0
    out = capsys.readouterr().out
    assert "follow" in out and "verify" in out and "forkcheck" in out

    assert cli.main(["notify", "--help"]) == 0
    assert "LPBOT_NOTIFY_URL" in capsys.readouterr().out


def test_cli_init_config_copies_clean_templates(tmp_path, capsys):
    out_dir = tmp_path / "my-config"
    assert cli.main(["init-config", "--out", str(out_dir)]) == 0
    expected = {"chains.yaml", "targets.yaml", "strategy.yaml", "risk.yaml", "observation.yaml"}
    assert {p.name for p in out_dir.glob("*.yaml")} == expected

    # Starter targets.yaml must be paper-only (zero live allocation)
    targets = yaml.safe_load((out_dir / "targets.yaml").read_text())
    assert all(v == 0 for v in targets["live_allocation_usd"].values())

    # Second run without --force skips existing files cleanly
    assert cli.main(["init-config", "--out", str(out_dir)]) == 0
    assert "Skipped existing" in capsys.readouterr().out


def test_cli_unknown_command_returns_2(capsys):
    assert cli.main(["no-such-cmd"]) == 2
    assert "unknown command" in capsys.readouterr().err
