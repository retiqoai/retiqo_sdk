# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""
Provisioning against a local WebSocket server that answers like an instance host
"""
import json

import pytest
import websockets
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from retiqo import provision_device
from retiqo.crypto.ec_key import ECKey


async def provision(answer):
    """Provision against a host that calls answer(request); returns the result and the request."""
    requests = []

    async def host(websocket, *_):
        requests.append(json.loads(await websocket.recv()))
        await websocket.send(json.dumps(answer(requests[0])))

    async with websockets.serve(host, "127.0.0.1", 0) as server:
        port = list(server.sockets)[0].getsockname()[1]
        result = await provision_device(f"ws://127.0.0.1:{port}/ws", "app-1", "agent-1")
    return result, requests[0]


def accept(request):
    return {"type": "join", "status": 0, "data": {"devaddress": request["data"]["deviceaddress"]}}


@pytest.mark.asyncio
async def test_provisioning_returns_the_address_and_key_it_registered():
    (address, private_key), request = await provision(accept)

    key = ECKey.from_private(private_key)
    assert request["type"] == "join"
    assert request["data"] == {
        "appid": "app-1",
        "devid": "agent-1",
        "deviceaddress": address,
        "x25519publickey": key.get_x25519_public_key_bytes().hex(),
    }
    assert key.get_address().hex() == address
    assert private_key.hex() not in json.dumps(request)


@pytest.mark.asyncio
async def test_provisioning_reports_why_the_host_refused():
    def refuse(_):
        return {"type": "error", "data": {"status": 1, "description": "Unknown agent"}}

    with pytest.raises(Exception, match="Unknown agent"):
        await provision(refuse)


def test_the_x25519_key_follows_from_the_private_key():
    key = ECKey.from_private(bytes(range(1, 33)))
    # Fixed: agents that are already provisioned have this key on record at their host
    assert key.get_x25519_public_key_bytes().hex() == "a1053b1809ee42047f5482496840ad51aeeb4cb9781ec886be1150e6ab04de58"
    assert ECKey.from_private(key.get_private_key_bytes()).get_x25519_public_key_bytes() == key.get_x25519_public_key_bytes()
    assert ECKey().get_x25519_public_key_bytes() != key.get_x25519_public_key_bytes()

    public_key = X25519PrivateKey.from_private_bytes(key.get_x25519_private_key_bytes()).public_key()
    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    assert raw == key.get_x25519_public_key_bytes()
