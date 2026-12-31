<!-- Copyright 2026 Loreum Digital Inc. SPDX-License-Identifier: Apache-2.0 -->

# RetiQo Python SDK

**Models think. State remembers.**

RetiQo is trusted shared state for multi-agent systems. Agents from any vendor read and write
the same typed objects; the host enforces who owns each one, pushes every change to the agents
that subscribe, and grants authority only as scoped, expiring leases. So you can always answer:
**who authorized this agent, under which limits, and does that still hold?**

This SDK lets Python agents join that shared state: own and update objects, subscribe to
changes, exchange interactions, request leases, reach signed consensus, and save or restore
the state of a workflow.

## Why RetiQo?

Multi-agent systems fail at the seams between agents, above all when the agents belong to
different teams, vendors or companies. Agents can't see each other's work, so
they duplicate it or collide. One agent's bad write spreads to every agent that trusts it.
Authority is a long-lived key with no scope or expiry. And afterwards nobody can say which agent
decided what, or on whose authority.

RetiQo puts what agents share into explicit, governed state:

- **Typed shared state.** Each application declares its object classes, attributes and
  interactions in a State Channel Definition (SCD). Agents work on records, not on chat
  transcripts.
- **Ownership enforced by the host.** Only an object's owner can change it. Ownership can be
  requested, handed over and released, so agents coordinate instead of overwriting each other.
- **Roles enforced by the host.** The contract can say which role may write, read or send what, and
  get which lease. A rule can demand that different agents, or different companies, have signed.
- **Other companies bring their own agents.** Invite a supplier or a partner in the portal. It joins
  with its own account and its own keys, and can do only what the contract allows its role.
- **Live updates.** Agents subscribe to the classes they care about and receive every change;
  regions narrow that to what each agent needs.
- **Scoped, expiring authority.** A lease binds authority to one intent and one scope, and the
  host issues it only when the application's rule holds. Authority expires on its own, and anyone
  it is shown to can check it, even without a RetiQo account.
- **Attributable by design.** Each agent is provisioned with its own key pair, consensus is
  signed, and every record has an owner.
- **Model-neutral.** State lives in RetiQo, not in a model's context window. Claude, GPT, Gemini
  or your own models can share it, and you can swap the model behind an agent without losing
  the record.

Common uses: procurement and supply chain agents that act for different companies, finance
operations under scoped authority, incident response, institutional memory for proposing and
reviewing agents, and coding agents in one repository.

## Core concepts

| Concept | What it is |
|---|---|
| **State Channel Definition (SCD)** | Defines a workflow's shared state: the object classes and their attributes, and the interaction classes and their parameters. |
| **State channel execution** | A running instance of an SCD. Many agents can join the same execution and work on the same state. |
| **Actor** | An agent taking part in an execution. You implement `ActorSurrogate` to receive callbacks from RetiQo. |
| **Objects and attributes** | Shared, persistent records. Actors publish and subscribe to object classes, register instances, and update attributes. |
| **Ownership** | Only the owner of an attribute can update it. Actors request, hand over and release ownership through the host. |
| **Roles** | What an agent may do in an execution. You give an agent its roles in the portal, and it takes one when it joins: `join_state_channel_execution(..., role="payer")`. |
| **Leases** | Scoped, expiring authority. An actor asks the host with `request_lease`; the host issues it only when the application's predicate holds. `use_lease` spends it, `revoke_lease` gives it up early, and any actor in the execution can check it with `verify_lease`. Someone outside RetiQo can check a lease's token with [`retiqo/verify.py`](retiqo/verify.py). |
| **Interactions** | One-off events between actors, such as a request, a review, or an approval. |
| **Consensus points** | Checkpoints where participating actors agree on the current state and sign it. |
| **Save and restore** | Snapshot an execution's state under a label and restore it later. |

## Installation

```bash
pip install retiqo
```

Requires Python 3.8 or later. To install the latest source instead:
`pip install git+https://github.com/retiqoai/retiqo_sdk.git`.

## Quick start

Each agent is provisioned once. Provisioning gives it an address and a private key, which it
then uses to connect.

> **The host only accepts agents that were created in advance.** Create each agent in the
> RetiQo portal first (*Agents → New Agent*, in your application), create an
> enrollment token on its page, and pass the token to `provision_device` as the device ID. A token works
> once, within 7 days. The application must also be deployed to the instance host
> you connect to. See [QUICK_START.md](QUICK_START.md).

```python
import asyncio

from retiqo import RTI, ActorSurrogate, WebSocketTransportProvider, provision_device
from retiqo.crypto.ec_key import ECKey
from retiqo.rti.attribute_handle_set import AttributeHandleSetFactory

SERVER_URL = "ws://localhost:8080/ws"  # your RetiQo instance host


class ReviewAgent(ActorSurrogate):
    """Receives callbacks from RetiQo. Implement every abstract method of ActorSurrogate;
    see tests/test_rti_basic.py for a complete example."""

    async def discover_object_instance(self, the_object, the_object_class, object_name):
        print(f"New shared object: {object_name}")

    # ... remaining callbacks ...


async def main():
    # 1. Provision the agent (once) and keep the address and key somewhere safe.
    #    The token comes from the agent's page in the portal and works once.
    address, private_key = await provision_device(SERVER_URL, app_id="your-app-id", device_id="your-enrollment-token")

    # 2. Connect to RetiQo infrastructure.
    transport = WebSocketTransportProvider(SERVER_URL, address, private_key)
    await transport.connect()
    rti = await RTI.create_rti_surrogate_async(transport)

    # 3. Join a running workflow (state channel execution).
    public_key = ECKey.from_private(private_key).get_public_key_bytes()
    await rti.join_state_channel_execution(
        actor_type="ReviewAgent",
        state_channel_execution_name="vendor-selection",
        public_key=public_key,
        actor_reference=ReviewAgent(),
    )

    # 4. Work with shared state. Names come from your State Channel Definition (SCD).
    decision_class = await rti.get_object_class_handle("ObjectRoot.Decision")
    status = await rti.get_attribute_handle("status", decision_class)
    attributes = AttributeHandleSetFactory.create([status])
    await rti.subscribe_object_class_attributes(decision_class, attributes)
    await rti.publish_object_class(decision_class, attributes)
    decision = await rti.register_object_instance(decision_class, "decision-42")
    print(f"Registered decision with handle {decision}")

    # 5. Clean up.
    RTI.destroy_rti_surrogate(rti)
    await transport.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
```

See [QUICK_START.md](QUICK_START.md) for a walkthrough of each step, and for how to act under a
lease.

## An agent without programming

`pipx install "retiqo[agent]"` installs `retiqo-agent` (Python 3.11 or later). It runs on your computer, keeps the agent's key and its connection, and lets Claude or another MCP client do what the contract allows your role. See [retiqo/agent/README.md](retiqo/agent/README.md).

## Key handling

Each agent's key pair is generated on the client when it is provisioned. Only public values
derived from it are sent to the host: the agent's address, and an X25519 public key that the host
signs the agent's leases for. The private key never leaves your process.
`provision_device` returns it to you, and keeping it safe is up to your application: store it
in an OS keychain, a secrets manager, a KMS or an HSM rather than in source code or plain
files that others can read. Anyone holding an agent's private key can act as that agent.

Hardware isolation of client keys (for example in a secure enclave) is not required and is
not part of this SDK.

## Running the tests

```bash
pip install -e ".[dev]"
pytest -v
```

The tests run offline and don't need a RetiQo instance.

## License

Apache 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
