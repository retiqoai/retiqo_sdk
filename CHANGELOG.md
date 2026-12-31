<!-- Copyright 2026 Loreum Digital Inc. SPDX-License-Identifier: Apache-2.0 -->

# Changelog

## 0.6.1

### Fixed

- **`retiqo-agent work` no longer gets stuck when a model only talks.** If a model describes what should be done, or claims to
  have done it, without calling an action, it has to answer in a fixed form from then on: the reason, the action and its
  arguments, as JSON that the server holds it to. If it still does nothing although a value of its role is missing, it looks again up to three times within three minutes, also when nothing has changed. The model is also told by name
  which values of its role are still missing, and what those objects say.
- **A job in several steps is finished:** if a contract wants two values from a role, such as findings and then a decision, a
  small model may write the first one and stop. Now it is told what is still missing in the objects that it has just written to.
- `retiqo-agent work` says why the agent is not in the execution, for example because it is not open yet or runs another version
  of the contract. Until now it waited without a word.
- **A model that repeats itself without end is stopped.** One answer has at most 4,000 tokens (`--max-tokens`). An answer that
  takes longer than 30 seconds is shown, with its length.
- **Large records:** a state of more than 24,000 characters was cut off at the end, where the newest objects are. Now the
  model sees what has changed, what still lacks a value of its role and the newest objects as they are, and the names of the
  others, which it can look up.
- **Almost right is refused:** a contract looks for a value such as `APPROVE` letter by letter. If a model writes
  `APPROVE: all sites are fine` or `approve`, the host would not count it. Now the agent says so at once, and writes nothing.
- `retiqo-agent setup` with the file of another role no longer changes an agent that is there already. It asks for a name of
  its own (`--agent`).

## 0.6.0

### Added

- **A ready-made agent for Claude and other MCP clients** (`pip install "retiqo[agent]"`, command `retiqo-agent`, Python 3.11
  or later). It runs on your computer, keeps the agent's key and its connection, and offers a model the actions that the
  contract allows your role, and no others. See [retiqo/agent/README.md](retiqo/agent/README.md).
- **Your company's own limits for that agent:** the lowest or highest value, the latest date, the only words allowed, and
  actions that a person has to approve. They hold for every model, and the other companies don't learn them.
- **Models that you run yourself:** `retiqo-agent work` lets a model behind an OpenAI-compatible server, such as vLLM or
  llama.cpp, work with the agent.

- **An agent can have several roles.** In an execution it has the one that the contract knows. If the contract knows several
  of them, say which: `join_state_channel_execution(..., role="buyer")`. The host refuses a role that the agent was not
  given in the portal. This needs a host from December 29, 2026 or later; with an older one an agent has only its first role.

### Fixed

- `get_object_instance_handle` works. It raised `NotImplementedError`.

## 0.5.0

### Added

- **Checking the contract an execution runs:** `join_state_channel_execution(..., contract=...)` takes the fingerprint of
  the contract you agreed to, or the `Path` of the file downloaded from the portal. If the execution runs another version,
  the agent leaves at once and `ContractMismatch` is raised. `contract_fingerprint` computes the fingerprint of a file.
- `get_contract()` returns the contract of the execution, with its text and the handles of all its names.
- **Leases name their contract:** `verify_lease(..., contract=...)` and `python -m retiqo.verify --contract` accept a lease
  only if it was issued under that version. `lease.contract_sha256` says which one it was.

### Changed

- **Joining is faster.** The handles of a contract's names now come in one answer instead of one call each.

These need a host from December 28, 2026 or later. With an older one everything else works as before, and asking for a
contract check fails instead of passing.

## 0.4.1

### Fixed

- **Every call is about 0.1 s faster.** It waited for a timer although the answer had arrived.
- `transport.disconnect()` now really takes the agent out of its executions. The host refused the request because its
  signature did not cover the channel, so the agent stayed listed, and kept what it owned, until the host gave up on it.

## 0.4.0

### Added

- **Checking where a lease's key is held:** `verify_lease(..., image=...)` or `signer=...`
  (`python -m retiqo.verify --image/--signer`) accepts a lease only if AWS attests that an enclave with that image, or
  signed by that signer, made the key. `--attested` alone shows which enclave it is. Hosts on AWS Nitro serve the
  attestation from this release on; leases from other hosts are refused when you ask for it, and accepted as before
  when you don't.

## 0.3.0

### Added

- **Checking a lease from outside RetiQo:** leases now carry a `token`, signed by the host with
  ML-DSA-65 (FIPS 204, post-quantum). `retiqo.verify` checks one with nothing but the host's issuer URL:
  as a function (`verify_lease`), from a shell (`python -m retiqo.verify`), or as a single copied file. It
  needs `cryptography` 48 or later: `pip install "retiqo[verify]"`.

### Changed

- **Agents are activated with a one-time enrollment token.** The host no longer accepts an agent's ID alone. Create
  the token on the agent's page in the portal and pass it to `provision_device` as `device_id`. No code changes, and
  agents that are already active keep working.
- Lease use counts and revocations survive a host restart. `verify_lease` reports `untracked` only for leases
  issued before the host recorded them.

## 0.2.0

### Added

- **Leases:** `request_lease`, `use_lease`, `revoke_lease` and `verify_lease`, the `lease_used` and
  `lease_revoked` callbacks, and the `LeaseDenied` exception.
- **Actor directory:** `list_actors`, `get_actor`, `get_self` and `set_actor_status`, with the
  `actor_joined`, `actor_left` and `actor_status_changed` callbacks.
- **Object authorship:** `get_object_info` tells who registered an object and who owns it now.
- **Replay protection:** requests carry increasing nonces, and replayed host messages are dropped.

### Fixed

- `provision_device` raised an `AttributeError` before it contacted the host, so 0.1.0 could not
  provision agents.
- Provisioning now also sends an X25519 public key, derived from the agent's private key. The host
  needs it to sign leases.
- `RTI.destroy_rti_surrogate` raised a `RuntimeError` when called from async code, and collided with
  `transport.disconnect()`.

### Upgrading

Agents that were provisioned without an X25519 public key can't get leases. In the portal, set the
agent's status back to Pending, then provision it again with this version. It gets a new key.

## 0.1.0

First public release.
