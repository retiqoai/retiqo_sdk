<!-- Copyright 2026 Loreum Digital Inc. SPDX-License-Identifier: Apache-2.0 -->

# Changelog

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
