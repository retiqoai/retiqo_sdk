# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""
Replay protection for websocket nonces.

Every websocket message is signed over its data and a 32-bit nonce. A sender counts its nonces
up for the life of a channel (NonceCounter), so a receiver that remembers what it has seen can
refuse a message it has seen before (NonceWindow). Messages can arrive slightly out of order, so
the window keeps the highest nonce seen and which of the WINDOW nonces below it were seen, like
IPsec's. Nonces are unsigned 32-bit numbers and do not wrap: a sender that runs out has to open
a new channel. The pipeline host and the Java client do the same (io.loreum.retiqo.ws.NonceWindow).
"""
import secrets

ACCEPTED = "ACCEPTED"
REPLAYED = "REPLAYED"
TOO_OLD = "TOO_OLD"

MAX_NONCE = 0xFFFFFFFF


class NonceCounter:
    """The nonces one side of a channel signs with: a random start, then one up per message."""

    def __init__(self, start=None):
        # Start in the lower half of the 32-bit space, so a channel has 2^31 nonces before it runs out.
        self._next = secrets.randbelow(1 << 31) if start is None else int(start) & MAX_NONCE

    def next(self) -> int:
        if self._next > MAX_NONCE:
            raise RuntimeError("this channel has used every nonce; open a new channel")
        n = self._next
        self._next += 1
        return n


class NonceWindow:
    """The nonces one side of a channel has received; each is accepted once."""

    WINDOW = 64

    def __init__(self):
        self.reset()

    def reset(self) -> None:
        """Forget every nonce seen (a new channel starts its own sequence)."""
        self._highest = -1
        self._seen = 0

    @property
    def highest(self) -> int:
        return self._highest

    def accept(self, nonce: int) -> str:
        """Record nonce if it is new; return ACCEPTED, REPLAYED or TOO_OLD."""
        n = int(nonce) & MAX_NONCE
        if self._highest < 0 or n > self._highest:
            shift = self.WINDOW if self._highest < 0 else n - self._highest
            self._seen = 0 if shift >= self.WINDOW else (self._seen << shift) & ((1 << self.WINDOW) - 1)
            self._seen |= 1
            self._highest = n
            return ACCEPTED
        behind = self._highest - n
        if behind >= self.WINDOW:
            return TOO_OLD
        bit = 1 << behind
        if self._seen & bit:
            return REPLAYED
        self._seen |= bit
        return ACCEPTED
