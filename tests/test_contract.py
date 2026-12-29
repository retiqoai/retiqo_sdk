# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""Checking the contract an execution runs, and looking up names without asking the host for each."""
import asyncio
import hashlib
import json

import pytest

from retiqo import ActorNotExecutionMember, ContractMismatch, RTIInternalError, contract_fingerprint
from retiqo.exceptions import UnimplementedService
from retiqo.rti.rti_surrogate_impl import RTISurrogateImpl
from retiqo.rti.rti_surrogate_stub import RTISurrogateStub

SCD = '{"name": "Payments", "version": "2"}'
SHA = hashlib.sha256(SCD.encode()).hexdigest()
ANSWER = {
    "id": "c-1", "name": "Payments", "version": "2", "sha256": "whatever the host says", "scd": SCD,
    "object_classes": {"objectroot.invoice": {"handle": 2, "attributes": {"approval": 5, "secondapproval": 6}}},
    "interaction_classes": {"interactionroot.pay": {"handle": 3, "parameters": {"invoice": 1}}},
}


class Host:
    """Records the calls. Knows handles 100 and up for everything the contract does not name."""

    def __init__(self, contract=ANSWER):
        self.calls = []
        self.contract = contract
        self.broken = 0

    async def send_object_recv_object(self, method, value, primitive=False):
        self.calls.append(method)
        await asyncio.sleep(0)
        if method == RTISurrogateStub.Method_joinStateChannelExecution:
            return [0, "", b"token"]
        if method == RTISurrogateStub.Method_getStateChannelDefinition:
            if self.broken:
                self.broken -= 1
                raise IOError("lost")
            return [0, "", json.dumps(self.contract) if self.contract else ""]
        if method == RTISurrogateStub.Method_resignStateChannelExecution:
            return [0, ""]
        return [0, "", 100]

    def count(self, method):
        return self.calls.count(method)


def agent(host):
    return RTISurrogateImpl(RTISurrogateStub(host))


async def join(rti, **options):
    return await rti.join_state_channel_execution("a", "e", b"key", object(), **options)


def run(coroutine):
    return asyncio.run(coroutine)


def test_the_expected_contract(tmp_path):
    file = tmp_path / "payments.scd"
    file.write_bytes(SCD.encode())

    async def check():
        for expected in (SHA, SHA.upper(), file, ["0" * 64, SHA]):
            host = Host()
            assert await join(agent(host), contract=expected) == b"token"
            assert host.count(RTISurrogateStub.Method_resignStateChannelExecution) == 0
    run(check())
    assert contract_fingerprint(file) == contract_fingerprint(SCD) == SHA


def test_another_contract_is_left_at_once():
    async def check():
        host = Host()
        rti = agent(host)
        with pytest.raises(ContractMismatch, match="Payments 2 with the fingerprint " + SHA):
            await join(rti, contract="0" * 64)
        assert host.calls == [RTISurrogateStub.Method_joinStateChannelExecution,
                              RTISurrogateStub.Method_getStateChannelDefinition,
                              RTISurrogateStub.Method_resignStateChannelExecution]
        with pytest.raises(ActorNotExecutionMember):
            await rti.get_contract()
    run(check())


def test_the_hosts_own_fingerprint_does_not_count():
    async def check():
        with pytest.raises(ContractMismatch):
            await join(agent(Host({**ANSWER, "sha256": "0" * 64})), contract="0" * 64)
    run(check())


def test_a_check_that_cannot_be_made_fails():
    async def check():
        host = Host(contract=None)  # from before it: an empty text
        with pytest.raises(ContractMismatch, match="needs an update"):
            await join(agent(host), contract=SHA)
        assert host.count(RTISurrogateStub.Method_resignStateChannelExecution) == 1
        host = Host()
        host.broken = 1
        with pytest.raises(RTIInternalError):
            await join(agent(host), contract=SHA)
        assert host.count(RTISurrogateStub.Method_resignStateChannelExecution) == 1
    run(check())


@pytest.mark.parametrize("wrong", ["", "payments.scd", SHA[:-1], []])
def test_nonsense_is_refused_before_joining(wrong):
    async def check():
        host = Host()
        with pytest.raises(ValueError):
            await join(agent(host), contract=wrong)
        assert host.calls == []
    run(check())


def test_names_are_asked_for_once():
    async def check():
        host = Host()
        rti = agent(host)
        await join(rti)
        assert await asyncio.gather(
            rti.get_object_class_handle("ObjectRoot.Invoice"), rti.get_attribute_handle("secondApproval", 2),
            rti.get_interaction_class_handle("InteractionRoot.Pay"), rti.get_parameter_handle("invoice", 3),
            rti.get_object_class_name(2), rti.get_attribute_name(5, 2), rti.get_interaction_class_name(3),
            rti.get_parameter_name(1, 3)) == [2, 6, 3, 1, "objectroot.invoice", "approval", "interactionroot.pay", "invoice"]
        assert host.calls == [RTISurrogateStub.Method_joinStateChannelExecution,
                              RTISurrogateStub.Method_getStateChannelDefinition]
        # What the contract does not name is for the host to answer
        assert await rti.get_attribute_handle("nosuch", 2) == 100
        assert await rti.get_attribute_handle("approval", 77) == 100
        assert json.loads(await rti.get_contract())["sha256"] == SHA

        await rti.resign_state_channel_execution(4)
        await join(rti)  # perhaps another contract
        await rti.get_object_class_handle("ObjectRoot.Invoice")
        assert host.count(RTISurrogateStub.Method_getStateChannelDefinition) == 2
    run(check())


def test_with_an_older_host_each_name_is_a_question():
    async def check():
        host = Host(contract=None)
        rti = agent(host)
        await join(rti)
        assert [await rti.get_object_class_handle("ObjectRoot.Invoice") for _ in range(3)] == [100] * 3
        assert host.count(RTISurrogateStub.Method_getStateChannelDefinition) == 1
        with pytest.raises(UnimplementedService):
            await rti.get_contract()
    run(check())


def test_a_failed_question_is_asked_again():
    async def check():
        host = Host()
        host.broken = 1
        rti = agent(host)
        await join(rti)
        assert await rti.get_object_class_handle("ObjectRoot.Invoice") == 100
        assert await rti.get_object_class_handle("ObjectRoot.Invoice") == 2
    run(check())
