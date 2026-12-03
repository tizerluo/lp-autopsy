"""Signer interface. NOT IMPLEMENTED: the signing model is an open owner decision (OQ-9).

The only implementation raises. There is no key handling, no signing and no submission anywhere in lpbot.
"""
from __future__ import annotations

from typing import Protocol

from lpbot.types import TxPlan

OQ9_MESSAGE = "OQ-9 pending: signing model not approved by owner"


class Signer(Protocol):
    def sign(self, plan: TxPlan): ...


class UnavailableSigner:
    """Placeholder until the owner rules on OQ-9."""

    def sign(self, plan: TxPlan):
        raise NotImplementedError("OQ-9 pending: signing model not approved by owner")
