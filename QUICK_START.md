<!-- Copyright 2026 Loreum Digital Inc. SPDX-License-Identifier: Apache-2.0 -->

# RetiQo Python SDK: Quick Start

This guide walks through connecting a Python agent to RetiQo and working with a workflow's shared
state. For what RetiQo is and why it exists, see the [README](README.md).

## 1. Install

```bash
pip install retiqo
```

## 2. Provision the agent

> **The host only accepts agents that were created in advance.** Before provisioning, create
> the agent in the RetiQo portal (*Agents → New Agent*) in your application. Then create an
> **enrollment token** on the agent's page and use it as `device_id` below. The token is the
> agent's ID plus a secret (`<agent-id>.<secret>`). It is shown once and works once, within
> 7 days; an ID without the secret is refused. The application must also be deployed to the
> instance host you connect to (an *App Deployment* in the portal).

Provisioning activates the agent: it generates its own key pair, registers its address with
the host, and moves the agent from Pending to Active. It returns the address and the private
key. Do this once per agent and store the key securely: it's what authenticates the agent and
signs its consensus. On later runs, connect with the stored address and key; don't provision
again.

The private key is generated on your side and is never sent to the host; only the address and a
public key are.
Keep it in an OS keychain, a secrets manager, a KMS or an HSM, not in source code. See
*Key handling* in the [README](README.md#key-handling).

```python
from retiqo import provision_device

address, private_key = await provision_device(
    "ws://localhost:8080/ws",   # your RetiQo instance host
    app_id="your-app-id",
    device_id="your-enrollment-token",
)
```

## 3. Implement an actor

An actor receives callbacks from RetiQo: new shared objects, attribute updates, interactions,
consensus announcements, and save/restore events. Subclass `ActorSurrogate` and implement all of
its abstract methods. `tests/test_rti_basic.py` has a complete implementation you can copy.

```python
from retiqo import ActorSurrogate


class ReviewAgent(ActorSurrogate):
    def __init__(self):
        self._base_state = None

    def set_base_state(self, base_state):
        self._base_state = base_state

    def get_base_state(self):
        return self._base_state

    async def discover_object_instance(self, the_object, the_object_class, object_name):
        print(f"New shared object: {object_name}")

    async def reflect_attribute_values(self, the_object, the_attributes, user_supplied_tag):
        print(f"Object {the_object} changed")

    # ... remaining callbacks ...
```

## 4. Connect and join a workflow

A workflow runs as a *state channel execution*: a live instance of a State Channel Definition
(SCD). The first agent creates it from the SCD you uploaded to the portal as a contract; every
agent, the first one included, then joins it.

```python
from retiqo import RTI, WebSocketTransportProvider
from retiqo.crypto.ec_key import ECKey

transport = WebSocketTransportProvider("ws://localhost:8080/ws", address, private_key)
await transport.connect()
rti = await RTI.create_rti_surrogate_async(transport)

# Only the first agent does this:
await rti.create_state_channel_execution("vendor-selection", "your-contract-id")

await rti.join_state_channel_execution(
    actor_type="ReviewAgent",  # the agent's name: unique in the execution
    state_channel_execution_name="vendor-selection",
    public_key=ECKey.from_private(private_key).get_public_key_bytes(),
    actor_reference=ReviewAgent(),
)
```

If another company hosts the execution, let the agent check that it runs the contract you accepted. Add
`contract="<fingerprint>"`, as the portal shows it, or `contract=Path("vendor-selection.scd")` with the file downloaded
there. If it runs any other version, the agent leaves before it read or wrote any shared state, and `ContractMismatch` is
raised.

## 5. Work with shared state

Classes and attributes are addressed by numeric handles. Look them up by their names in your SCD;
a class name includes its parents, as in `ObjectRoot.Decision`.

```python
from retiqo.rti.attribute_handle_set import AttributeHandleSetFactory
from retiqo.rti.supplied_attributes import SuppliedAttributesFactory

decision_class = await rti.get_object_class_handle("ObjectRoot.Decision")
status = await rti.get_attribute_handle("status", decision_class)

# Declare what this agent reads and writes.
attributes = AttributeHandleSetFactory.create([status])
await rti.subscribe_object_class_attributes(decision_class, attributes)
await rti.publish_object_class(decision_class, attributes)

# Create a shared record and update it.
decision = await rti.register_object_instance(decision_class, "decision-42")

values = SuppliedAttributesFactory.create()
values.add(status, b"approved")
await rti.update_attribute_values(decision, values, b"")
```

Other agents subscribed to the same class see the new object through `discover_object_instance`
and its changes through `reflect_attribute_values`.

## 6. Act under a lease

A lease is authority for one agent and one intent. The host issues it only when a rule in your SCD
holds. This one allows a payment once the decision is approved:

```json
"predicates": [
  {"name": "decisionApproved",
   "definition": {"entity": "ObjectRoot.Decision", "attribute": "status", "equals": "approved"}}
],
"lease_rules": [
  {"name": "payVendor", "intent": "pay_vendor", "predicate": "decisionApproved", "priority": 100,
   "template": {"ttl_seconds": 300, "single_use": true, "max_uses": 1, "requires_consensus": false}}
]
```

Say in the scope what the lease is for. When the scope is an object's name, the rule is checked for
that object, so an approved decision never opens the way for another one:

```python
import json

from retiqo import LeaseDenied

try:
    lease = json.loads(await rti.request_lease("pay_vendor", requested_scope="decision-42"))
except LeaseDenied as e:
    print(f"Not allowed: {e}")  # the host's reason
else:
    # Any agent in the execution can check it: valid, used, expired or revoked
    print(json.loads(await rti.verify_lease(lease["id"]))["status"])

    await rti.use_lease(lease["id"], lease["scope_hash"])
    # ... now make the payment ...
```

`revoke_lease(lease["id"], reason)` gives an unused lease up early.

### When someone outside RetiQo carries out the action

A supplier's API or a payment service can check the lease itself, without a RetiQo account. Send it
`lease["token"]` over an encrypted connection, and call `use_lease` after it has accepted, not before. Give it
your host's issuer URL once, separately; it is on every lease in the portal. On its side:

```bash
pip install "retiqo[verify]"      # or copy retiqo/verify.py, which needs only cryptography>=48
```

```python
from retiqo.verify import verify_lease, LeaseRejected

try:
    lease = verify_lease(token, issuer="https://gateway.retiqo.ai/<host id>",
                         intent="pay_vendor", scope="decision-42", live=True)
except LeaseRejected as e:
    print(f"Refused: {e}")
else:
    print(f"{lease.principal_name} (name not verified) allows {lease.intent} until {lease.expires_at}")
```

With `live=True` it also asks the host whether the lease was used or revoked. The checker has to remember the
`lease.id` values it accepted until they expire, and accept each at most `lease.max_uses` times. The token proves
what was authorized, not who presents it.

It can also check where the host's signing key is held. Add `signer="<PCR8>"` (or `image="<PCR0>"` for one exact
version), and the lease is accepted only if AWS attests that an enclave signed by that signer made the key. Get the
value from the host's operator, separately from any lease. `python -m retiqo.verify --attested` shows which enclave a
lease's key comes from.

To accept only leases that were issued under rules it knows, the checker adds `contract="<fingerprint>"`, the contract's
fingerprint from the portal.

If the scope has to say more, or the rule looks at several classes, use JSON and name the objects by
class: `{"amount": "15000", "bind": {"Decision": "decision-42", "Budget": "q3"}}`. The scope can stay
empty while each class in the rule has only one object. When the host can't tell which object is
meant, it refuses the lease and says so.

## 7. Agree on state and keep a snapshot

- **Consensus points:** `register_state_channel_consensus_point(label, tag)` asks participating
  agents to agree on the current state. Each agent confirms with a signed
  `consensus_point_achieved(...)`.
- **Save and restore:** `request_state_channel_save(label)` snapshots the execution, and
  `request_state_channel_restore(label)` brings it back.

## 8. Clean up

```python
RTI.destroy_rti_surrogate(rti)
await transport.disconnect()
```

## Key components

- **`RTI`**: factory for creating connections to RetiQo infrastructure
- **`RTISurrogate`**: the main interface for every RetiQo service
- **`ActorSurrogate`**: the interface your agent implements to receive callbacks
- **`WebSocketTransportProvider`**: authenticated WebSocket transport
- **`retiqo.scd`**: higher-level base classes (`BaseState`, `BaseActor`, `BaseEntity`,
  `BaseInteraction`) for building agents on top of an SCD
- **`retiqo.exceptions`**: typed exceptions for every service
