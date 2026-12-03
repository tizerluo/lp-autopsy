"""Offline HyperSync joins: sender evidence follows transaction hashes across pages."""
from __future__ import annotations

import pytest

from lpbot.rotation.onchain_universe import HyperSync


H1, H2 = "0x" + "11" * 32, "0x" + "22" * 32
A1, A2 = "0x" + "aa" * 20, "0x" + "bb" * 20


def query(pages):
    calls = []

    def post(body):
        calls.append(body)
        return pages.pop(0)

    hs = HyperSync("bsc", post=post)
    logs, _ = hs.logs(0, 20, [{}], ["address", "transaction_hash"], transaction_fields=["hash", "from"])
    return logs, calls, hs.calls


def test_join_uses_hash_across_pages_and_never_the_transaction_array_position():
    logs, bodies, count = query([
        {"data": [{"logs": [{"address": A1, "transaction_hash": H1},
                              {"address": A2, "transaction_hash": H2}],
                    "transactions": [{"hash": H2, "from": A2}]}], "next_block": 10},
        {"data": [{"logs": [], "transactions": [{"hash": H1, "from": A1}]}], "next_block": 20},
    ])
    assert [log["transaction_from"] for log in logs] == [A1, A2]
    assert count == len(bodies) == 2 and bodies[1]["from_block"] == 10
    assert all(body["join_mode"] == "Default" for body in bodies)
    assert all(body["field_selection"]["transaction"] == ["hash", "from"] for body in bodies)


@pytest.mark.parametrize("transactions,log_hash", [
    ([{"hash": H1, "from": A1}, {"hash": H1, "from": A2}], H1),
    ([{"hash": H2, "from": A1}], H1),
    ([{"hash": H1, "from": "0xwrong"}], H1),
    ([{"hash": "", "from": A1}], None),
    ([{"hash": H1, "from": A1}], None),
])
def test_ambiguous_or_malformed_sender_evidence_stays_unavailable(transactions, log_hash):
    logs, _, count = query([{"data": [{"logs": [{"address": A1, "transaction_hash": log_hash}],
                                       "transactions": transactions}], "next_block": 20}])
    assert len(logs) == 1 and logs[0]["transaction_from"] is None
    assert count == 1
