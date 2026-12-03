from pathlib import Path
import re
import shutil
import tempfile

import pytest
import yaml

from lpbot import config as app_config, fixtures_io


def pytest_addoption(parser):
    parser.addoption("--online", action="store_true", default=False, help="run tests that hit live RPC (read-only)")


def pytest_configure(config):
    config.addinivalue_line("markers", "online: needs network (read-only RPC); skipped unless --online")
    # Run before collection: test modules cache CONFIG_DIR / loaded settings at import time, and scenario
    # helpers copy the whole directory. A fixture would be too late for those paths. Deployment management
    # settings must not opt unrelated tests in; management tests explicitly write their own block afterward.
    temporary = tempfile.TemporaryDirectory(prefix="lpbot-test-config-")
    config.add_cleanup(temporary.cleanup)
    baseline = Path(temporary.name) / "config"
    shutil.copytree(app_config.CONFIG_DIR, baseline)
    strategy_path = baseline / "strategy.yaml"
    strategy = yaml.safe_load(strategy_path.read_text())
    strategy["management"] = {"since": None}
    # Existing scenario/golden tests retain their registered four arms; WIDE tests opt in explicitly.
    for arm in ("k6", "k10"):
        strategy.get("shadow", {}).pop(arm, None)
    # Preserve historical runner config-hash goldens; FLASH scenarios explicitly set their own activation key.
    strategy.pop("accounting", None)
    strategy.pop("gas_since", None)
    strategy.pop("gas_usd_per_rebalance_by_chain", None)
    strategy_path.write_text(yaml.safe_dump(strategy))
    # APR scenarios opt in explicitly; retain historical runner configuration hashes for unrelated golden tests.
    targets_path = baseline / "targets.yaml"
    targets_path.write_text(re.sub(r",\n\s+eff_apr_method_since: null}[^\n]*", "}", targets_path.read_text()))
    # Keep pre-P1-R1 golden config hashes intact. Risk-layer tests explicitly opt in to the new keys.
    risk_path = baseline / "risk.yaml"
    risk = yaml.safe_load(risk_path.read_text())
    for key in ("risk_layers_since", "live_slot", "live_slot_drawdown_exit"):
        risk["kill"].pop(key, None)
    risk_path.write_text(yaml.safe_dump(risk))
    patch = pytest.MonkeyPatch()
    patch.setattr(app_config, "CONFIG_DIR", baseline)
    config.add_cleanup(patch.undo)


def pytest_collection_modifyitems(config, items):
    if config.getoption("--online"):
        return
    skip = pytest.mark.skip(reason="online test; use --online")
    for item in items:
        if "online" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def runs():
    r = fixtures_io.live_runs()
    assert r, "no recorded fixture runs"
    return r


@pytest.fixture(scope="session")
def smoke_run(runs):
    return next(p for p in runs if p.name.startswith("smoke_"))
