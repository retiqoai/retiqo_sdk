# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""Websocket nonces: a device counts up per channel, and replays are refused."""
import asyncio
import json

import pytest

from retiqo.ws.nonce import ACCEPTED, REPLAYED, TOO_OLD, MAX_NONCE, NonceCounter, NonceWindow


def test_counter_counts_up_from_a_random_start_in_the_lower_half():
    c = NonceCounter()
    first = c.next()
    assert 0 <= first < (1 << 31)
    assert [c.next() for _ in range(3)] == [first + 1, first + 2, first + 3]


def test_counter_refuses_to_wrap():
    c = NonceCounter(start=MAX_NONCE)
    assert c.next() == MAX_NONCE
    with pytest.raises(RuntimeError, match="open a new channel"):
        c.next()


def test_window_accepts_each_nonce_once():
    w = NonceWindow()
    assert w.accept(100) == ACCEPTED
    assert w.accept(100) == REPLAYED
    assert w.accept(101) == ACCEPTED
    assert w.accept(101) == REPLAYED


def test_window_accepts_slightly_late_nonces_once():
    w = NonceWindow()
    for n in (100, 103, 102, 101):
        assert w.accept(n) == ACCEPTED
    assert w.accept(102) == REPLAYED
    assert w.highest == 103


def test_window_refuses_nonces_too_far_behind_and_wrapping():
    w = NonceWindow()
    w.accept(1000)
    assert w.accept(1000 - NonceWindow.WINDOW) == TOO_OLD
    assert w.accept(1000 - NonceWindow.WINDOW + 1) == ACCEPTED
    w.accept(MAX_NONCE)
    assert w.accept(0) == TOO_OLD


def test_window_reset_starts_a_new_sequence():
    w = NonceWindow()
    w.accept(90000)
    w.reset()
    assert w.accept(5) == ACCEPTED


class _FakeSocket:
    def __init__(self, replies=()):
        self.sent = []
        self.replies = list(replies)

    async def send(self, data):
        self.sent.append(json.loads(data.decode("utf-8")))

    async def recv(self):
        return self.replies.pop(0)


def test_transport_signs_consecutive_nonces_on_a_channel(monkeypatch):
    from retiqo.ws import message
    from retiqo.transport.websocket_transport import WebSocketTransportProvider

    monkeypatch.setattr(message.Message, "sign", lambda self, key, data=None: None)  # nonces, not crypto
    monkeypatch.setattr("retiqo.transport.websocket_transport.ECKey.from_private", staticmethod(lambda b: None))
    t = WebSocketTransportProvider("ws://unused", device_address="00", private_key=b"\x01" * 32)
    open_reply = json.dumps({"type": "open", "nonce": 7, "data": {"status": 0, "channelid": "c1"}}).encode()
    t._websocket = _FakeSocket([open_reply])
    t._connected = True

    async def go():
        t._channel_id = await t._open_channel()
        await t.send(b"\x01")
        await t.send(b"\x02")

    asyncio.run(go())
    nonces = [m["nonce"] for m in t._websocket.sent]
    assert nonces == [nonces[0], nonces[0] + 1, nonces[0] + 2]
    assert t._channel_id == "c1"


@pytest.mark.asyncio  # before Python 3.10, the transport needs a running event loop
async def test_transport_drops_a_replayed_host_message():
    from retiqo.transport.websocket_transport import WebSocketTransportProvider

    t = WebSocketTransportProvider("ws://unused", device_address="00", private_key=b"\x01" * 32)
    t._host_nonces.accept(7)  # the open channel result
    assert t._fresh_from_host({"type": "payload", "nonce": 8})
    assert not t._fresh_from_host({"type": "payload", "nonce": 8})
    assert not t._fresh_from_host({"type": "payload", "nonce": 7})
    assert t._fresh_from_host({"type": "payload", "nonce": 9})


def test_a_close_request_is_signed_over_its_channel():
    """The host checks the signature against the channel's id and else refuses, so the agent would not leave."""
    from retiqo.ws.message import CloseChannelRequest

    assert CloseChannelRequest("ab12").get_verification_data() == b"ab12"
