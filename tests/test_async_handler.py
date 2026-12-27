# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""Requests and answers over one connection."""
import asyncio
import struct
import time

import pytest

from retiqo.transport.async_handler import AsyncHandler


def _packet(sequence: int, body: bytes = b"") -> bytes:
    pdu = b"\x01" + struct.pack("<H", sequence) + b"\x00\x00" + body
    return struct.pack("<q", len(pdu)) + pdu


class Host:
    """Answers each request at once, or not at all."""

    def __init__(self, answers=True):
        self.answers = answers
        self.connected = True
        self.queue = asyncio.Queue()

    def is_connected(self):
        return self.connected

    async def send(self, data):
        if self.answers:
            self.queue.put_nowait(_packet(struct.unpack("<H", data[9:11])[0], b"answer"))

    async def recv(self):
        if not self.connected:
            raise Exception("Not connected")
        return await self.queue.get()

    async def disconnect(self):
        self.connected = False


def test_an_answer_is_returned_as_soon_as_it_arrives():
    async def run():
        handler = AsyncHandler(Host())
        await handler.open()
        start = time.perf_counter()
        for i in range(20):
            assert (await handler.send_recv(_packet(i), timeout=5)).endswith(b"answer")
        took = time.perf_counter() - start
        together = await asyncio.gather(*(handler.send_recv(_packet(i), timeout=5) for i in range(50)))
        assert [struct.unpack("<H", a[9:11])[0] for a in together] == list(range(50))
        await handler.close()
        return took

    assert asyncio.run(run()) < 0.5  # it was 0.1 s for each


def test_what_nobody_asked_for_is_a_callback():
    async def run():
        host = Host(answers=False)
        handler = AsyncHandler(host)
        await handler.open()
        host.queue.put_nowait(_packet(7, b"news"))
        assert (await handler.recv_callback(timeout=2)).endswith(b"news")
        with pytest.raises(IOError, match="Timeout"):
            await handler.send_recv(_packet(8), timeout=0.05)
        await handler.close()

    asyncio.run(run())


def test_a_request_fails_when_the_connection_closes():
    async def run():
        host = Host(answers=False)
        handler = AsyncHandler(host)
        await handler.open()
        waiting = asyncio.ensure_future(handler.send_recv(_packet(1), timeout=30))
        await asyncio.sleep(0.05)
        host.connected = False
        with pytest.raises(IOError, match="closed"):
            await asyncio.wait_for(waiting, 5)
        with pytest.raises(IOError, match="closed"):
            await handler.send_recv(_packet(2), timeout=30)

    asyncio.run(run())
