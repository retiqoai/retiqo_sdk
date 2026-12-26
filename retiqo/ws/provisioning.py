# Copyright 2026 Loreum Digital Inc
# SPDX-License-Identifier: Apache-2.0
"""
Device provisioning utilities
"""
import asyncio
import websockets
import json
from typing import Tuple, Optional
from retiqo.ws.message import ProvisioningRequest, ProvisioningResult


async def provision_device(server_url: str, app_id: str, device_id: str) -> Tuple[str, bytes]:
    """
    Provision a device and return (device_address, private_key)

    The host only accepts devices (agents) created in advance: create the agent in the
    RetiQo portal, in the application `app_id`, and create an enrollment token on its page. Pass
    that token as `device_id`. It works once, for 7 days; the agent's ID alone is rejected.
    Provision each agent once and store the returned key; reconnect with it afterwards.

    The key pair is generated locally. Only public values are sent to the host: the address and
    an X25519 public key, both derived from the key pair. The host signs the agent's leases for
    the X25519 key. The private key never leaves this process: it is returned to the caller,
    who is responsible for storing it securely (for example in an OS keychain, a secrets
    manager, a KMS or an HSM) and reusing it on every later connection.
    
    Args:
        server_url: WebSocket server URL (e.g., "ws://localhost:8080/ws")
        app_id: Application ID (the application must be deployed to this host)
        device_id: The agent's enrollment token from the portal, ``<agent id>.<secret>``. It works once.
        
    Returns:
        Tuple of (device_address_hex, private_key_bytes)
        
    Raises:
        Exception: If provisioning fails
    """
    from retiqo.crypto.ec_key import ECKey
    
    websocket = None
    try:
        # Generate device key pair on client side
        ec_key = ECKey()
        private_key = ec_key.get_private_key_bytes()
        device_address = ec_key.get_address().hex()
        
        # Connect to WebSocket for provisioning
        websocket = await websockets.connect(server_url, open_timeout=10)
        
        # Send the provisioning request with the device's public values only
        provision_request = ProvisioningRequest(
            app_id, device_id, device_address, ec_key.get_x25519_public_key_bytes().hex()
        )
        request_json = json.dumps(provision_request.to_dict())
        await websocket.send(request_json.encode('utf-8'))
        
        # Wait for provisioning response
        response = await websocket.recv()
        if isinstance(response, bytes):
            response_str = response.decode('utf-8')
        elif isinstance(response, str):
            response_str = response
        else:
            raise Exception("Unexpected response type from provisioning")
        
        result_dict = json.loads(response_str)
        
        # Check if it's an error result
        if result_dict.get("type") == "error":
            error_data = result_dict.get("data", {})
            error_status = error_data.get("status", 0)
            error_desc = error_data.get("description", "Unknown error")
            raise Exception(f"Provisioning failed: {error_desc} (status: {error_status})")
        
        provision_result = ProvisioningResult.from_dict(result_dict)
        
        if provision_result.status != 0:
            raise Exception(f"Provisioning failed: {provision_result.description}")
        
        # Verify the address returned by host matches what we sent
        # Try both camelCase and lowercase (server may return either)
        returned_address = provision_result.data.get("devAddress") or provision_result.data.get("devaddress")
        
        if not returned_address:
            raise Exception(f"Provisioning result missing device address. Data: {provision_result.data}")
        
        if returned_address.lower() != device_address.lower():
            raise Exception(f"Device address mismatch. Expected: {device_address}, Got: {returned_address}")
        
        # Return the address and private key (private key was generated on device, not from server)
        return (device_address, private_key)
    finally:
        if websocket:
            try:
                await websocket.close()
            except Exception:
                pass

