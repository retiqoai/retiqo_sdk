# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""
Lease calls: what goes to the host, and how its answers come back. And disconnecting.
"""
import asyncio
import json

import pytest

import retiqo
from retiqo import RTI, LeaseDenied
from retiqo.exceptions import ActorNotExecutionMember, RTIInternalError
from retiqo.rti.rti_exceptions import RTIExceptions
from retiqo.rti.rti_surrogate_impl import RTISurrogateImpl
from retiqo.rti.rti_surrogate_stub import RTISurrogateStub

LEASE = json.dumps({"id": "lease-1", "intent": "pay_vendor"})


class Session:
    """Answers every call with the same [code, reason, value]."""

    def __init__(self, *answer):
        self.answer = list(answer)
        self.calls = []

    async def send_object_recv_object(self, method, value, single):
        self.calls.append((method, value))
        return self.answer


def connect(*answer):
    session = Session(*answer)
    return RTISurrogateImpl(RTISurrogateStub(session)), session


@pytest.mark.asyncio
async def test_lease_calls():
    rti, session = connect(RTIExceptions.Exception_Null, None, LEASE)

    assert await rti.request_lease("pay_vendor") == LEASE
    assert await rti.use_lease("lease-1", "scope") == LEASE
    assert await rti.verify_lease("lease-1") == LEASE
    assert await rti.revoke_lease("lease-1", "not needed") is None
    assert session.calls == [
        (RTISurrogateStub.Method_requestLease, ["pay_vendor", "", ""]),
        (RTISurrogateStub.Method_useLease, ["lease-1", "scope"]),
        (RTISurrogateStub.Method_verifyLease, "lease-1"),
        (RTISurrogateStub.Method_revokeLease, ["lease-1", "not needed"]),
    ]


@pytest.mark.asyncio
async def test_a_refused_lease_carries_the_hosts_reason():
    rti, _ = connect(RTIExceptions.Exception_LeaseDenied, "Predicate evaluation failed")
    with pytest.raises(LeaseDenied, match="Predicate evaluation failed"):
        await rti.request_lease("pay_vendor")


@pytest.mark.asyncio
async def test_other_failures_are_not_refusals():
    rti, _ = connect(RTIExceptions.Exception_ActorNotExecutionMember, "join first")
    with pytest.raises(ActorNotExecutionMember):
        await rti.request_lease("pay_vendor")

    rti, session = connect()
    session.answer = None
    with pytest.raises(RTIInternalError):
        await rti.verify_lease("lease-1")


@pytest.mark.asyncio
async def test_disconnecting_from_async_code():
    class IdleSession(Session):
        closed = False

        async def recv_callback(self):
            await asyncio.sleep(60)

        async def close(self):
            self.closed = True

    session = IdleSession()
    rti = RTISurrogateImpl(RTISurrogateStub(session))
    rti.start_callback_thread()
    await asyncio.sleep(0)
    callbacks = rti._callback_task

    RTI.destroy_rti_surrogate(rti)
    await asyncio.sleep(0.01)

    assert callbacks.done()
    assert session.closed


def test_version():
    assert retiqo.__version__ == "0.4.1"
