"""PAYBACK-FIX C: status rows follow each primary scale's own book and receipt."""
from copy import deepcopy
import json

import pytest

from lpbot.ops import PaperRunner
from lpbot.paper import BookKey
from lpbot.v3math import get_sqrt_ratio_at_tick

from test_c100_mint_exit_cap import POOL, T0, iso
from test_p1_management import managed_engine, primary


def status_runner(tmp_path, eng):
    def offline(*args, **kwargs):
        raise AssertionError("status must not request an RPC")

    runner = PaperRunner(tmp_path / "state", cfg_dir=eng.cfg_dir, clock=lambda: eng.now, rpc_factory=offline)
    runner.dir.mkdir()
    runner.engine = eng
    runner.state = {"polls": {}, "errors": {}}
    return runner


def slot_rows(markdown):
    return {row.split(" | ")[0][2:]: row for row in markdown.splitlines() if row.startswith("| main/")}


def test_json_and_markdown_use_each_scale_book_and_exact_decision_key(tmp_path):
    eng = managed_engine(tmp_path, scales={"k1000": 1000, "dust": 50}, arms=("primary", "strict"), backups=1)
    eng.run_until(T0)
    risk, dust = primary(eng), primary(eng, scale="dust")
    ctx = eng.ctx[POOL]
    entry = eng.ledger.deploy(dust, ctx, T0 + 1, 200, 400, *eng.u_pair(POOL, T0 + 1))
    assert entry.kind == "remint"
    risk_decision = {"ts": T0 + 1, "key": tuple(risk.key), "action": "hold", "reason": "risk scale holds"}
    dust_decision = {"ts": T0 + 1, "key": list(dust.key), "action": "remint", "reason": "dust range changed"}
    eng.decisions += [risk_decision, dust_decision]
    other_pool = next(pool for pool in eng.members["main"] if pool != POOL)
    for offset, key in enumerate((BookKey("other", POOL, "primary", "dust"),
                                  BookKey("main", other_pool, "primary", "dust"),
                                  BookKey("main", POOL, "strict", "dust"),
                                  BookKey("main", POOL, "primary", "other")), 2):
        eng.decisions.append({"ts": T0 + offset, "key": tuple(key), "action": "blocked", "reason": "other book"})
    runner = status_runner(tmp_path, eng)
    runner.write_status()
    status = json.loads((runner.dir / "status.json").read_text())
    slot = status["slots"]["main"]
    large, small = slot["scales"]["k1000"], slot["scales"]["dust"]
    assert large["position"] == slot["position"]
    assert large["in_range"] is slot["in_range"] is True
    assert large["last_decision"] == slot["last_decision"] == {**risk_decision, "key": list(risk.key)}
    assert small["position"] == {"tick_lower": 200, "tick_upper": 400, "liquidity": dust.position.liquidity,
                                  "price_lower": 1.0001 ** 200, "price_upper": 1.0001 ** 400}
    assert small["in_range"] is False and small["last_decision"] == dust_decision
    # Existing slot-level meanings remain those of the risk scale for dashboard readers.
    assert slot["book_state"] == risk.state
    assert slot["position"]["tick_lower"] == risk.position.tick_lower
    assert slot["position"]["tick_upper"] == risk.position.tick_upper
    rows = slot_rows((runner.dir / "status.md").read_text())
    assert f"[{risk.position.tick_lower},{risk.position.tick_upper}) IN" in rows["main/k1000"]
    assert "risk scale holds" in rows["main/k1000"] and "dust range changed" not in rows["main/k1000"]
    assert "[200,400) OUT" in rows["main/dust"] and "dust range changed" in rows["main/dust"]
    assert "risk scale holds" not in rows["main/dust"]


@pytest.mark.parametrize("scale", ["k1000", "dust"])
@pytest.mark.parametrize("edge", ["lower", "upper"])
def test_scale_range_edges_are_lower_inclusive_upper_exclusive_in_json_and_markdown(tmp_path, scale, edge):
    eng = managed_engine(tmp_path, scales={"k1000": 1000, "dust": 50})
    eng.run_until(T0)
    ctx = eng.ctx[POOL]
    dust = primary(eng, scale="dust")
    assert eng.ledger.deploy(dust, ctx, T0 + 1, 200, 400, *eng.u_pair(POOL, T0 + 1)).kind == "remint"
    selected = primary(eng, scale=scale).position
    tick = selected.tick_lower if edge == "lower" else selected.tick_upper
    ctx.rp.tick, ctx.rp.sqrt_price_x96 = tick, get_sqrt_ratio_at_tick(tick)
    runner = status_runner(tmp_path, eng)
    runner.write_status()
    slot = json.loads((runner.dir / "status.json").read_text())["slots"]["main"]
    rows = slot_rows((runner.dir / "status.md").read_text())
    for name in ("k1000", "dust"):
        pos = primary(eng, scale=name).position
        expected = pos.tick_lower <= tick < pos.tick_upper
        assert slot["scales"][name]["in_range"] is expected, (name, edge, tick)
        assert f"[{pos.tick_lower},{pos.tick_upper}) {'IN' if expected else 'OUT'}" in rows[f"main/{name}"]
    assert slot["scales"][scale]["in_range"] is (edge == "lower")


@pytest.mark.parametrize("state", ["absent", "pending", "idle"])
def test_scale_without_open_position_does_not_borrow_risk_scale_fields(tmp_path, state):
    eng = managed_engine(tmp_path, scales={"k1000": 1000, "dust": 50})
    dust = primary(eng, scale="dust")
    if state == "pending":
        # Open only k1000, leaving the dust book genuinely never opened.
        eng._management.execute(primary(eng), eng.ctx[POOL], T0, eng.u_pair(POOL, T0),
                                eng.slot_level("main", POOL, T0), eng.range_cfg("main", "primary", POOL, T0),
                                400000)
    else:
        if state == "absent":
            del eng.ledger.books[dust.key]
        eng.run_until(T0)
        if state == "idle":
            eng.ledger.exit(dust, eng.ctx[POOL], T0 + 1, *eng.u_pair(POOL, T0 + 1))
    runner = status_runner(tmp_path, eng)
    status = runner.status()
    slot = status["slots"]["main"]
    assert slot["position"] is not None and slot["in_range"] is True
    rows = slot_rows(runner.render_status_md(status))
    if state == "absent":
        assert "dust" not in slot["scales"] and "main/dust" not in rows
    else:
        assert dust.state == state
        assert slot["scales"]["dust"]["position"] is None
        assert slot["scales"]["dust"]["in_range"] is None
        assert " | none | " in rows["main/dust"]
        if state == "pending":
            assert slot["scales"]["dust"]["last_decision"] is None
            assert rows["main/dust"].endswith(" | n/a |")


def test_coalesced_last_decision_is_kept_even_before_current_week(tmp_path):
    eng = managed_engine(tmp_path, scales={"k1000": 1000, "dust": 50})
    eng.run_until(T0 + 8 * 86400)
    key = BookKey("main", POOL, "primary", "dust")
    last = next(row for row in reversed(eng.decisions) if row["key"] == tuple(key))
    assert last["ts"] < eng.now - 7 * 86400
    assert len([row for row in eng.decisions if row["key"] == tuple(key)]) == 2
    runner = status_runner(tmp_path, eng)
    before = deepcopy(eng.decisions)
    status = runner.status()
    assert status["slots"]["main"]["scales"]["dust"]["last_decision"] == last
    row = slot_rows(runner.render_status_md(status))["main/dust"]
    assert iso(last["ts"]).replace("+00:00", "Z") in row
    assert last["action"] in row
    assert eng.decisions == before
