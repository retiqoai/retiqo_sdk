# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""
RetiQo Python SDK: trusted shared state for multi-agent systems
"""

__version__ = "0.6.0"
__author__ = "Loreum Digital Inc"

from retiqo.rti.rti_surrogate import RTISurrogate
from retiqo.rti.rti import RTI
from retiqo.rti.actor_surrogate import ActorSurrogate
from retiqo.rti.contract import contract_fingerprint
from retiqo.transport.websocket_transport import WebSocketTransportProvider
from retiqo.ws.provisioning import provision_device
from retiqo.exceptions import (
    RTIException,
    RTIInternalError,
    ActorNotExecutionMember,
    ObjectNotKnown,
    AttributeNotDefined,
    StateChannelExecutionDoesNotExist,
    StateChannelExecutionAlreadyExists,
    LeaseDenied,
    ContractMismatch,
)

__all__ = [
    "RTI",
    "RTISurrogate",
    "ActorSurrogate",
    "WebSocketTransportProvider",
    "provision_device",
    "contract_fingerprint",
    "RTIException",
    "RTIInternalError",
    "ActorNotExecutionMember",
    "ObjectNotKnown",
    "AttributeNotDefined",
    "StateChannelExecutionDoesNotExist",
    "StateChannelExecutionAlreadyExists",
    "LeaseDenied",
    "ContractMismatch",
]

