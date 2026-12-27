# Copyright 2026 Loreum Digital Inc.
# SPDX-License-Identifier: Apache-2.0
"""Attestation documents like AWS's Nitro Security Module makes, signed by a made-up AWS."""

import datetime
import hashlib
import json

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID


def cbor(value):
    def head(major, n):
        for size, code in ((1, 24), (2, 25), (4, 26), (8, 27)):
            if n < 24:
                return bytes([major << 5 | n])
            if n < 1 << (8 * size):
                return bytes([major << 5 | code]) + n.to_bytes(size, "big")
    if value is None:
        return b"\xf6"
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        return head(3, len(value.encode())) + value.encode()
    if isinstance(value, list):
        return head(4, len(value)) + b"".join(map(cbor, value))
    return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())


class FakeAws:
    """A root, an intermediate and the module's certificate, which is valid for three hours."""

    def __init__(self, at, seed=1):
        self.at = at
        self.root_key, self.root = self._issue("root", None, None, 3650, True, seed * 1000 + 1)
        self.zone_key, self.zone = self._issue("zone", self.root_key, self.root, 1, True, seed * 1000 + 2)
        self.key, self.certificate = self._issue("module", self.zone_key, self.zone, 0.125, False, seed * 1000 + 3)
        self.fingerprint = hashlib.sha256(self.der(self.root)).hexdigest()

    def _issue(self, name, issuer_key, issuer, days, ca, scalar):
        key = ec.derive_private_key(scalar, ec.SECP384R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        start = datetime.datetime.fromtimestamp(self.at - 60, datetime.timezone.utc)
        return key, (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer.subject if issuer else subject)
                     .public_key(key.public_key()).serial_number(scalar)
                     .not_valid_before(start).not_valid_after(start + datetime.timedelta(days=days))
                     .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
                     .sign(issuer_key or key, hashes.SHA384()))

    @staticmethod
    def der(certificate):
        return certificate.public_bytes(serialization.Encoding.DER)

    def document(self, user_data, key=None, **changes):
        if not isinstance(user_data, bytes):
            user_data = json.dumps(user_data).encode()
        payload = {"module_id": "i-0-enc0", "digest": "SHA384", "timestamp": self.at * 1000 + 5,
                   "pcrs": {i: (bytes([0xA0 + i]) * 48 if i in (0, 1, 2, 8) else bytes(48)) for i in range(16)},
                   "certificate": self.der(self.certificate), "cabundle": [self.der(self.root), self.der(self.zone)],
                   "public_key": None, "user_data": user_data, "nonce": None}
        payload.update(changes)
        protected, body = cbor({1: -35}), cbor(payload)
        r, s = decode_dss_signature((key or self.key).sign(cbor(["Signature1", protected, b"", body]), ec.ECDSA(hashes.SHA384())))
        return cbor([protected, {}, body, r.to_bytes(48, "big") + s.to_bytes(48, "big")])
