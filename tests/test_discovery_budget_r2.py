"""Optional sampling cannot spend the legacy collector's retry/page budget."""
from __future__ import annotations

import urllib.error

import pytest

from lpbot.rotation import onchain_universe as OU


POOL, PARTIAL = "0x" + "11" * 20, "0x" + "22" * 20
DEPS = [{"swap_topic": OU.T_SWAP_PCS}]


def old_page(body):
    return {"data": [{"logs": [{"address": POOL}, {"address": POOL}]}], "next_block": body["to_block"]}


def test_optional_page_limit_discards_all_partial_logs_before_full_legacy_restart():
    calls = []

    def post(body):
        calls.append(body)
        if "transaction" in body["field_selection"]:
            return {"data": [{"logs": [{"address": PARTIAL}], "transactions": []}],
                    "next_block": body["from_block"] + 1}
        return old_page(body)

    hs = OU.HyperSync("bsc", post=post)
    result = OU.sample_activity(hs, DEPS, 200, [(0, 100), (100, 200)])
    optional = [body for body in calls if "transaction" in body["field_selection"]]
    legacy = [body for body in calls if "transaction" not in body["field_selection"]]
    assert len(optional) == OU.OPTIONAL_PAGES
    assert [(body["from_block"], body["to_block"]) for body in legacy] == [(0, 100), (100, 200)]
    assert all(body["field_selection"]["log"] == OU.ACTIVITY_FIELDS for body in legacy)
    assert result["counts"] == {POOL: 4} and result["n_logs"] == 4
    assert result["samples"] == [] and result["enrichment_error"]
    assert hs.calls == OU.OPTIONAL_PAGES + 2


def test_elapsed_optional_budget_restarts_window_and_never_starts_another_join(monkeypatch):
    clock, calls = [0.0], []
    monkeypatch.setattr(OU.time, "monotonic", lambda: clock[0])

    def post(body):
        calls.append(body)
        if "transaction" in body["field_selection"]:
            clock[0] += OU.OPTIONAL_WINDOW_S + 1
            return {"data": [{"logs": [{"address": PARTIAL}], "transactions": []}],
                    "next_block": body["to_block"]}
        return old_page(body)

    result = OU.sample_activity(OU.HyperSync("bsc", post=post), DEPS, 200, [(0, 100), (100, 200)])
    assert sum("transaction" in body["field_selection"] for body in calls) == 1
    assert [(body["from_block"], body["to_block"]) for body in calls[1:]] == [(0, 100), (100, 200)]
    assert result["counts"] == {POOL: 4} and result["samples"] == []


@pytest.mark.parametrize("failure", [429, 500, "timeout"])
def test_optional_has_no_retry_or_backoff_but_legacy_retry_is_retained(failure):
    calls, waits, legacy_attempts = [], [], [0]

    def post(body):
        calls.append(body)
        if "transaction" in body["field_selection"]:
            if failure == "timeout":
                raise TimeoutError("synthetic optional timeout")
            raise urllib.error.HTTPError("https://synthetic.invalid", failure, "synthetic", {}, None)
        legacy_attempts[0] += 1
        if legacy_attempts[0] < 3:
            raise urllib.error.HTTPError("https://synthetic.invalid", 500, "synthetic", {}, None)
        return old_page(body)

    hs = OU.HyperSync("bsc", post=post, sleep=waits.append)
    result = OU.sample_activity(hs, DEPS, 100, [(0, 100)])
    assert len(calls) == hs.calls == 4
    assert sum("transaction" in body["field_selection"] for body in calls) == 1
    assert waits == [1.0, 2.0]  # only the old-field request retains its original retry backoff
    assert result["counts"] == {POOL: 2} and result["samples"] == []


def test_native_optional_read_checks_deadline_and_uses_short_socket_timeout(monkeypatch):
    clock, calls, chunks = [0.0], [], [0]
    monkeypatch.setattr(OU.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(OU.secrets, "get", lambda _: "unit-test-token")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read1(self, size):
            chunks[0] += 1
            assert chunks[0] <= 5, "a continuously arriving body must still meet the optional read deadline"
            clock[0] += OU.OPTIONAL_TIMEOUT_S
            return b" "

    def urlopen(request, timeout):
        calls.append(timeout)
        clock[0] += 4
        return Response()

    monkeypatch.setattr(OU.urllib.request, "urlopen", urlopen)
    hs = OU.HyperSync("bsc")
    with pytest.raises(OU.DiscoveryUnavailable, match="time_budget"):
        hs.query({}, optional=True)
    assert calls == [OU.OPTIONAL_TIMEOUT_S] and hs.calls == 1
    assert OU.OPTIONAL_WINDOW_S <= clock[0] <= OU.OPTIONAL_WINDOW_S + OU.OPTIONAL_TIMEOUT_S
