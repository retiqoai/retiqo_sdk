# Copyright 2026 Loreum Digital Inc.
# SPDX-License-Identifier: Apache-2.0
"""Checking a lease from outside RetiQo (retiqo/verify.py). Leases here are made as LEASE_SPEC.md describes."""

import base64
import hashlib
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

mldsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")
try:
    mldsa.MLDSA65PrivateKey.generate()
except Exception:  # cryptography 47 has the class but not the algorithm
    pytest.skip("needs cryptography 48 or later", allow_module_level=True)

from retiqo import verify  # noqa: E402
from retiqo.verify import IssuerUnavailable, LeaseRejected, scope_hash, verify_lease  # noqa: E402
from tests.fake_nitro import FakeAws  # noqa: E402

VERIFY = Path(__file__).resolve().parent.parent / "retiqo" / "verify.py"
ISSUER = "https://gateway.example/host-a"
NOW = 1_798_000_000


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Host:
    def __init__(self, seed):
        self.key = mldsa.MLDSA65PrivateKey.from_seed_bytes(bytes([seed]) * 32)
        self.public = self.key.public_key().public_bytes_raw()
        self.kid = b64(hashlib.sha256(self.public).digest())
        self.keys = {"keys": [{"kty": "AKP", "alg": "ML-DSA-65", "use": "sig", "kid": self.kid, "pub": b64(self.public)}]}

    def sign(self, claims, header=None):
        header = {"alg": "ML-DSA-65", "typ": "retiqo-lease+jwt", "kid": self.kid, **(header or {})}
        signed = b64(json.dumps(header).encode()) + "." + b64(json.dumps(claims).encode())
        return signed + "." + b64(self.key.sign(signed.encode()))


HOST_A, HOST_B = Host(1), Host(2)


def claims(**changes):
    out = {"iss": ISSUER, "jti": "7f1c0d6e-6f0e-4d7a-9f43-0d7f7b1c2a10", "sub": "ab" * 20, "iat": NOW, "exp": NOW + 300,
           "principal": {"id": "acct-1", "name": "Acme"}, "app_id": "app", "execution_id": "exec-1",
           "intent": "pay", "consensus_id": "", "scope_hash": scope_hash("pay", "exec-1", "invoice-42"), "max_uses": 1}
    out.update(changes)
    return {k: v for k, v in out.items() if v is not None}


def check(token, **kwargs):
    options = dict(issuer=ISSUER, intent="pay", scope="invoice-42", keys=HOST_A.keys, now=NOW + 1)
    options.update(kwargs)
    return verify_lease(token, **options)


def test_a_good_lease():
    lease = check(HOST_A.sign(claims()))
    assert (lease.intent, lease.holder, lease.principal_name, lease.max_uses) == ("pay", "ab" * 20, "Acme", 1)


def test_the_contract_it_was_issued_under():
    sha = "ab" * 32
    token = HOST_A.sign(claims(contract={"id": "c-1", "sha256": sha}))
    assert check(token).contract_sha256 == check(token, contract=sha.upper()).contract_sha256 == sha
    assert check(token, contract=["00" * 32, sha]).contract_id == "c-1"
    with pytest.raises(LeaseRejected, match="different contract"):
        check(token, contract="00" * 32)
    for unusable in (None, "x", {"sha256": 5}, {}):
        old = HOST_A.sign(claims(contract=unusable))
        assert check(old).contract_sha256 == ""
        with pytest.raises(LeaseRejected, match="does not say"):
            check(old, contract=sha)
    for nonsense in ("", "abc", []):
        with pytest.raises(ValueError):
            check(token, contract=nonsense)


@pytest.mark.parametrize("token, options, reason", [
    (HOST_A.sign(claims()), {"now": NOW + 331}, "expired"),
    (HOST_A.sign(claims()), {"now": NOW - 60}, "future"),
    (HOST_A.sign(claims()), {"intent": "refund"}, "allows 'pay'"),
    (HOST_A.sign(claims()), {"scope": "invoice-43"}, "different scope"),
    (HOST_A.sign(claims()), {"scope": None, "scope_hash": "00" * 32}, "different scope"),
    (HOST_A.sign(claims()), {"issuer": "https://gateway.example/host-b"}, "not by the issuer"),
    # Another host, signing properly with its own key, claims to be host A
    (HOST_B.sign(claims()), {}, "not signed with the issuer's current key"),
    (HOST_B.sign(claims(), {"kid": HOST_A.kid}), {}, "signature"),
    (HOST_A.sign(claims(), {"alg": "none"}), {}, "not a RetiQo lease"),
    (HOST_A.sign(claims(), {"typ": "JWT"}), {}, "not a RetiQo lease"),
    (HOST_A.sign(claims(), {"crit": ["x"]}), {}, "not a RetiQo lease"),
    (HOST_A.sign(claims(max_uses=None)), {}, "lacks"),
    (HOST_A.sign(claims(exp="never")), {}, "lacks"),
    (HOST_A.sign(claims(principal="Acme")), {}, "lacks"),
    ("", {}, "no lease token"),
    ("a.b", {}, "not a lease token"),
    ("?.?.?", {}, "not a lease token"),
])
def test_refused(token, options, reason):
    with pytest.raises(LeaseRejected, match=reason):
        check(token, **options)


def test_changed_tokens_are_refused():
    header, _, signature = HOST_A.sign(claims()).split(".")
    with pytest.raises(LeaseRejected, match="signature"):
        check(header + "." + b64(json.dumps(claims(exp=NOW + 10**6)).encode()) + "." + signature)
    token = HOST_A.sign(claims())
    for changed in (token[:-1], token + "=", token + "A", token.replace(".", "..", 1)):
        with pytest.raises(LeaseRejected):
            check(changed)


def test_issuer_must_be_https():
    for issuer in ("http://gateway.example/h", "gateway.example/h", "urn:retiqo:host:1", "", None):
        with pytest.raises(ValueError):
            check(HOST_A.sign(claims()), issuer=issuer)


@pytest.fixture
def site():
    """A host's two public endpoints."""
    class Handler(BaseHTTPRequestHandler):
        answers = {}

        def do_GET(self):
            path = self.path
            status, body = self.answers.get(path, (404, {"error": "not found"}))
            self.send_response(status)
            if status == 302:
                self.send_header("Location", body)
                body = {}
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Handler.issuer = "http://127.0.0.1:%d/host" % server.server_port
    Handler.answers = {"/host/.well-known/jwks.json": (200, HOST_A.keys)}
    yield Handler
    server.shutdown()


def test_live_status(site):
    lease = claims(iss=site.issuer)
    token = HOST_A.sign(lease)
    question = "/host/api/lease-status?id=" + lease["jti"]
    options = dict(issuer=site.issuer + "/", keys=None, live=True)
    with pytest.raises(IssuerUnavailable):  # no answer is not a yes
        check(token, **options)
    for status in ("used", "revoked", "unknown", "expired"):
        site.answers[question] = (200, {"id": lease["jti"], "status": status})
        with pytest.raises(LeaseRejected, match=status):
            check(token, **options)
    site.answers[question] = (200, {"id": "another", "status": "valid"})
    with pytest.raises(IssuerUnavailable):
        check(token, **options)
    site.answers[question] = (200, {"id": lease["jti"], "status": "valid"})
    assert check(token, **options).id == lease["jti"]


def test_keys_are_not_taken_from_a_redirect(site):
    site.answers["/other"] = (200, HOST_B.keys)
    site.answers["/host/.well-known/jwks.json"] = (302, "/other")
    with pytest.raises(IssuerUnavailable):
        check(HOST_B.sign(claims(iss=site.issuer)), issuer=site.issuer, keys=None)


def test_the_file_works_on_its_own(tmp_path, site):
    import time
    copy = tmp_path / "check_lease.py"
    copy.write_text(VERIFY.read_text())
    now = int(time.time())
    lease = tmp_path / "lease.json"
    lease.write_text(json.dumps({"id": "x", "token": HOST_A.sign(claims(iss=site.issuer, iat=now, exp=now + 60))}))

    def run(*args):
        return subprocess.run([sys.executable, str(copy), "--issuer", site.issuer, *args, str(lease)],
                              capture_output=True, text=True, cwd=tmp_path)
    good = run("--intent", "pay", "--scope", "invoice-42")
    assert good.returncode == 0 and "ACCEPTED" in good.stdout and "Not checked: live status" in good.stdout
    bad = run("--intent", "refund")
    assert bad.returncode == 1 and "REJECTED" in bad.stdout


# --- where the key is held --------------------------------------------------------------------------

AWS = FakeAws(NOW - 86400)  # attested a day ago: its certificate has expired since, which is normal
KEY = {"type": "retiqo-lease-key", "alg": "ML-DSA-65", "kid": HOST_A.kid}
IMAGE, SIGNER = "a0" * 48, "a8" * 48


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setattr(verify, "AWS_NITRO_ROOT", AWS.fingerprint)
    return AWS


def test_attested(aws):
    token, document = HOST_A.sign(claims()), aws.document(KEY)
    assert check(token).enclave is None
    enclave = check(token, attestation=document).enclave
    assert (enclave.image, enclave.signer, enclave.attested_at) == (IMAGE, SIGNER, NOW - 86400)
    check(token, attestation=document, image=IMAGE.upper(), signer=["00", SIGNER])
    for wrong in ({"image": "a1" * 48}, {"signer": "a1" * 48}):
        with pytest.raises(LeaseRejected, match="not the one you expect"):
            check(token, attestation=document, **wrong)


def test_attestations_that_prove_nothing(aws, monkeypatch):
    token, other = HOST_A.sign(claims()), FakeAws(NOW - 86400, seed=2)
    zeros = {i: bytes(48) for i in range(16)}
    late = (NOW + 86400 * 5) * 1000
    for reason, document in {
        "another key": aws.document(dict(KEY, kid=HOST_B.kid)),
        "another key ": aws.document(dict(KEY, type="something-else")),
        "another key  ": aws.document(b"not json"),
        "debug mode": aws.document(KEY, pcrs=zeros),
        "do not come from AWS": other.document(KEY),
        "chain is broken": aws.document(KEY, cabundle=[aws.der(aws.root), other.der(other.zone)]),
        "chain is broken ": other.document(KEY, cabundle=[aws.der(aws.root), aws.der(aws.zone)]),
        "signature is wrong": aws.document(KEY, key=other.key),
        "not valid when it was made": aws.document(KEY, timestamp=late),
        # The module's own certificate may not issue another one
        "one that may not": aws.document(KEY, cabundle=[aws.der(aws.root), aws.der(aws.zone), aws.der(aws.certificate)]),
        "not valid": aws.document(KEY, cabundle=[aws.der(aws.root)]),
        "not a COSE_Sign1": b"\x80",
        "encoding is broken": b"\x84",
        "encoding is broken ": aws.document(KEY) + b"\x00",
        "not valid ": aws.document(KEY, cabundle="x"),
        "no certificate chain": aws.document(KEY, cabundle=[]),
    }.items():
        with pytest.raises(LeaseRejected, match=reason.strip()):
            check(token, attestation=document)
    monkeypatch.undo()  # the real AWS root
    with pytest.raises(LeaseRejected, match="do not come from AWS"):
        check(token, attestation=aws.document(KEY))


def test_every_altered_attestation_is_refused(aws):
    document = aws.document(KEY)
    unprotected = document.index(b"\xa0", 1)
    for i in range(0, len(document), 5):
        if i != unprotected:
            with pytest.raises(LeaseRejected):
                verify.verify_attestation(document[:i] + bytes([document[i] ^ 1]) + document[i + 1:], HOST_A.public)


def test_attestation_from_the_issuer(aws, site):
    token = HOST_A.sign(claims(iss=site.issuer))
    question = "/host/api/lease-key-attestation?kid=" + HOST_A.kid
    options = dict(issuer=site.issuer, keys=None, attested=True)
    with pytest.raises(IssuerUnavailable):
        check(token, **options)
    site.answers[question] = (200, {"kid": HOST_A.kid, "document": ""})
    with pytest.raises(LeaseRejected, match="no attestation"):
        check(token, **options)
    site.answers[question] = (200, {"kid": HOST_A.kid, "document": b64(aws.document(KEY))})
    assert check(token, **options).enclave.image == IMAGE


def test_a_genuine_document_from_aws():
    """Made by a real Nitro enclave in 2023; from github.com/evervault/attestation-doc-validation (Apache-2.0)."""
    text = (Path(__file__).parent / "data" / "aws_attestation_document.b64").read_text()
    document = base64.b64decode(text)
    _, pcrs, at = verify._read_attestation(document)
    assert (at, len(pcrs)) == (1695049410, 16)
    with pytest.raises(LeaseRejected, match="another key"):  # genuine, but not about a RetiQo key
        verify.verify_attestation(document, HOST_A.public)
