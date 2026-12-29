"""Check a RetiQo lease without a RetiQo account.

For whoever is asked to carry out what a lease allows: an API, a payment service, a relayer. This file
stands on its own. Copy it, or install it with ``pip install "retiqo[verify]"``. The only package it needs
is ``cryptography`` 48 or later (Python 3.9 or later), because leases are signed with ML-DSA-65, the
post-quantum signature standard FIPS 204.

    from retiqo.verify import verify_lease, LeaseRejected

    try:
        lease = verify_lease(token, issuer="https://gateway.retiqo.ai/<host id>",
                             intent="pay_invoice", scope="invoice-42", live=True)
    except LeaseRejected as e:
        refuse(str(e))

From a shell, with the token (or the whole lease as JSON) as argument, in a file, or on stdin:

    python -m retiqo.verify --issuer https://gateway.retiqo.ai/<host id> --intent pay_invoice --scope invoice-42 --live lease.json

What stays with the caller:

* Learn the issuer from the principal once, over a channel you trust. Never take it from the token: any
  RetiQo host can issue leases that name itself.
* Remember each accepted ``lease.id`` until it expires, and accept it at most ``lease.max_uses`` times.
* A token proves what was authorized, not who presents it. ``lease.holder`` is the agent's address.
* ``lease.principal_name`` is the name the account gave at sign-up. RetiQo has not verified it.

Under which rules it was issued: a lease names the contract of its execution, by the SHA-256 of the exact text. Give the
fingerprint you agreed on (``contract=``, ``--contract``) to accept only leases issued under that version. The host signs
this, so it can be held to it, but it does not prove that the host applied the contract.

Where the signing key is held: give the enclave image (``image=``, ``--image``) or image signer (``signer=``,
``--signer``) that you expect, and the lease is accepted only if AWS vouches that such an enclave made its key. The
host serves a document signed by AWS's hardware, which is checked here against AWS's root certificate. Learn the
values as you learn the issuer: over a channel you trust, not from the lease. ``attested=True`` (``--attested``) alone
shows which enclave it is, in ``lease.enclave``, and proves little: anyone can run an enclave that vouches for any key.

The format is described in LEASE_SPEC.md, section 7.
"""

import base64
import binascii
import datetime
import hashlib
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ALGORITHM = "ML-DSA-65"
TOKEN_TYPE = "retiqo-lease+jwt"
PUBLIC_KEY_BYTES = 1952
SIGNATURE_BYTES = 3309
MAX_TOKEN_CHARS = 64 * 1024
MAX_ANSWER_BYTES = 256 * 1024

# SHA-256 of the AWS Nitro Enclaves root certificate (G1), as published at
# https://docs.aws.amazon.com/enclaves/latest/user/verify-root.html
AWS_NITRO_ROOT = "641a0321a3e244efe456463195d606317ed7cdcc3c1756e09893f3c68f79bb5b"

__all__ = ["verify_lease", "fetch_keys", "live_status", "scope_hash", "fetch_attestation", "verify_attestation",
           "VerifiedLease", "Enclave", "LeaseRejected", "IssuerUnavailable"]


class LeaseRejected(Exception):
    """The lease does not authorize this action. The message says why."""


class IssuerUnavailable(LeaseRejected):
    """The issuer could not be asked for its keys or the lease's status, so the lease is not accepted."""


class VerifiedLease:
    """A lease whose signature, issuer and time were checked."""

    def __init__(self, claims):
        self.claims = claims
        self.id = claims["jti"]
        self.issuer = claims["iss"]
        self.holder = claims["sub"]
        self.intent = claims["intent"]
        self.scope_hash = claims["scope_hash"]
        self.execution_id = claims["execution_id"]
        self.app_id = claims.get("app_id", "")
        self.consensus_id = claims.get("consensus_id", "")
        self.issued_at = claims["iat"]
        self.expires_at = claims["exp"]
        self.max_uses = claims["max_uses"]
        self.principal_id = claims["principal"]["id"]
        self.principal_name = claims["principal"].get("name", "")
        contract = claims.get("contract")
        contract = contract if isinstance(contract, dict) else {}
        self.contract_id = _text(contract.get("id"))  #: empty if the host is too old to say
        self.contract_sha256 = _text(contract.get("sha256")).lower()  #: the fingerprint of the exact contract, or empty
        self.enclave = None  #: the :class:`Enclave` that vouches for the signing key, if that was checked

    def __repr__(self):
        return "VerifiedLease(id=%r, intent=%r, holder=%r)" % (self.id, self.intent, self.holder)


class Enclave:
    """The AWS Nitro enclave that vouches for a lease signing key, as AWS attests it."""

    def __init__(self, pcrs, attested_at):
        self.image = pcrs[0].hex()  #: PCR0, the measurement of the exact enclave image
        self.signer = pcrs[8].hex() if any(pcrs.get(8, b"")) else ""  #: PCR8, the certificate the image was signed with
        self.pcrs = {index: value.hex() for index, value in pcrs.items()}
        self.attested_at = attested_at  #: when, in seconds

    def __repr__(self):
        return "Enclave(image=%r, signer=%r)" % (self.image, self.signer)


def verify_lease(token, *, issuer, intent, scope=None, scope_hash=None, keys=None, live=False, leeway=30,
                 now=None, attested=False, image=None, signer=None, attestation=None, contract=None):
    """Return the lease if ``token`` is a genuine, unexpired lease from ``issuer``, else raise LeaseRejected.

    :param token: the lease's ``token``
    :param issuer: the issuer URL you trust for this principal (see the top of this file)
    :param intent: the intent this action needs. None accepts any: check ``lease.intent`` yourself
    :param scope: the scope this action needs, exactly as the agent requested it. With neither ``scope`` nor
        ``scope_hash``, any scope is accepted: check ``lease.scope_hash`` yourself
    :param scope_hash: instead of ``scope``, the hash itself
    :param keys: the issuer's key set, if you already have it (see :func:`fetch_keys`)
    :param live: also ask the issuer whether the lease was used or revoked
    :param leeway: seconds of clock difference to allow
    :param now: the time to check against, in seconds; the current time if None
    :param attested: also require that a Nitro enclave vouches for the signing key. Without ``image`` or ``signer``
        any enclave will do: check ``lease.enclave`` yourself
    :param image: the enclave image (PCR0, hex) to require, or several. Implies ``attested``
    :param signer: the enclave image signer (PCR8, hex) to require, or several. Implies ``attested``
    :param attestation: the attestation document, if you already have it (see :func:`fetch_attestation`)
    :param contract: the fingerprint (SHA-256, hex) of the contract the lease must have been issued under, or several
    """
    contracts = _fingerprints(contract)
    issuer = _issuer(issuer)
    header, claims, signed, signature = _parse(token)
    if header.get("alg") != ALGORITHM or header.get("typ") != TOKEN_TYPE or "crit" in header:
        raise LeaseRejected("this is not a RetiQo lease token (header %s)" % json.dumps(header)[:200])
    if claims.get("iss") != issuer:
        raise LeaseRejected("the lease was issued by %r, not by the issuer you trust (%s)" % (claims.get("iss"), issuer))

    public = _find_key(keys if keys is not None else fetch_keys(issuer), header.get("kid"))
    _check_signature(public, signed, signature)

    # Only now can the claims be believed.
    _check_claims(claims)
    lease = VerifiedLease(claims)
    now = time.time() if now is None else now
    if now >= lease.expires_at + leeway:
        raise LeaseRejected("the lease expired at %s" % _utc(lease.expires_at))
    if now < lease.issued_at - leeway:
        raise LeaseRejected("the lease is dated in the future (%s)" % _utc(lease.issued_at))
    if intent is not None and lease.intent != intent:
        raise LeaseRejected("the lease allows %r, not %r" % (lease.intent, intent))
    if scope is not None:
        scope_hash = _scope_hash(lease.intent, lease.execution_id, scope)
    if scope_hash is not None and lease.scope_hash.lower() != scope_hash.lower():
        raise LeaseRejected("the lease was issued for a different scope")
    if contracts and lease.contract_sha256 not in contracts:
        raise LeaseRejected("the lease was issued under a different contract (%s)" % lease.contract_sha256
                            if lease.contract_sha256 else "the lease does not say under which contract it was issued")
    if attested or image or signer or attestation is not None:
        if attestation is None:
            attestation = fetch_attestation(issuer, header["kid"])
        lease.enclave = verify_attestation(attestation, public, image=image, signer=signer)
    if live:
        status = live_status(lease)
        if status != "valid":
            raise LeaseRejected("the issuer says the lease is %s" % status)
    return lease


def _text(value):
    return value if isinstance(value, str) else ""


def _fingerprints(contract):
    if contract is None:
        return []
    out = [str(one).strip().lower() for one in ([contract] if isinstance(contract, str) else contract)]
    if not out or any(len(one) != 64 or set(one) - set("0123456789abcdef") for one in out):
        raise ValueError("contract must be a contract's fingerprint: 64 characters, 0-9 and a-f")
    return out


def fetch_keys(issuer):
    """The issuer's published key set. Keep it for a few minutes at most, so that a rotated key is noticed."""
    return _get_json(_issuer(issuer) + "/.well-known/jwks.json")


def fetch_attestation(issuer, kid):
    """AWS's attestation of the key with this ``kid``, from the issuer. It does not change, so it can be kept."""
    answer = _get_json(_issuer(issuer) + "/api/lease-key-attestation?" + urllib.parse.urlencode({"kid": kid}))
    if not isinstance(answer.get("document"), str) or not answer["document"]:
        raise LeaseRejected("the issuer has no attestation for the key that signed the lease")
    return _b64(answer["document"])


def live_status(lease):
    """``valid``, ``used``, ``expired``, ``revoked`` or ``unknown``, from the issuer now."""
    answer = _get_json(lease.issuer + "/api/lease-status?" + urllib.parse.urlencode({"id": lease.id}))
    if answer.get("id") != lease.id or not isinstance(answer.get("status"), str):
        raise IssuerUnavailable("the issuer gave no usable answer about the lease's status")
    return answer["status"]


def scope_hash(intent, execution_id, scope):
    """The hash a lease carries for this intent, execution and requested scope."""
    return hashlib.sha256(("%s|%s|%s" % (intent, execution_id, scope or "")).encode("utf-8")).hexdigest()


_scope_hash = scope_hash  # verify_lease has a parameter of the same name


# --- the token ------------------------------------------------------------------------------------


def _parse(token):
    if not isinstance(token, str) or not token.strip():
        raise LeaseRejected("no lease token (an empty token means the host could not sign it for outsiders)")
    token = token.strip()
    parts = token.split(".")
    if len(token) > MAX_TOKEN_CHARS or len(parts) != 3:
        raise LeaseRejected("this is not a lease token")
    return _json(_b64(parts[0])), _json(_b64(parts[1])), (parts[0] + "." + parts[1]).encode("ascii"), _b64(parts[2])


def _b64(text):
    """Strict base64url without padding: one spelling for each value."""
    try:
        data = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise LeaseRejected("this is not a lease token (bad encoding)") from None
    if base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii") != text:
        raise LeaseRejected("this is not a lease token (bad encoding)")
    return data


def _json(data):
    def no_duplicates(pairs):
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("duplicate name")
        return out

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=no_duplicates)
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise LeaseRejected("this is not a lease token (bad JSON)")
    return value


def _check_claims(claims):
    def number(value):
        return isinstance(value, int) and not isinstance(value, bool)

    texts = all(isinstance(claims.get(name), str) and claims[name]
                for name in ("jti", "sub", "intent", "scope_hash", "execution_id"))
    principal = claims.get("principal")
    if (not texts or not number(claims.get("iat")) or not number(claims.get("exp"))
            or not number(claims.get("max_uses")) or claims["max_uses"] < 1
            or not isinstance(principal, dict) or not isinstance(principal.get("id"), str)):
        raise LeaseRejected("the lease lacks information this version needs")


# --- the issuer's key -----------------------------------------------------------------------------


def _find_key(keys, kid):
    for key in keys.get("keys", []) if isinstance(keys, dict) else []:
        if (isinstance(key, dict) and isinstance(kid, str) and key.get("kid") == kid
                and key.get("kty") == "AKP" and key.get("alg") == ALGORITHM and isinstance(key.get("pub"), str)):
            public = _b64(key["pub"])
            if len(public) != PUBLIC_KEY_BYTES:
                raise LeaseRejected("the issuer published a key of the wrong size")
            return public
    raise LeaseRejected("the lease was not signed with the issuer's current key")


def _check_signature(public, signed, signature):
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
    except ImportError:
        raise RuntimeError("checking a lease needs ML-DSA-65: pip install 'cryptography>=48'") from None
    try:
        MLDSA65PublicKey.from_public_bytes(public).verify(signature, signed)
    except UnsupportedAlgorithm:
        raise RuntimeError("this build of the cryptography package has no ML-DSA-65; "
                           "use the wheels from PyPI, version 48 or later") from None
    except (InvalidSignature, ValueError):
        raise LeaseRejected("the signature is not the issuer's") from None


# --- AWS's attestation of the key ------------------------------------------------------------------


def verify_attestation(document, public_key, *, image=None, signer=None):
    """Return the :class:`Enclave` that vouches for ``public_key``, or raise LeaseRejected.

    ``document`` is the attestation document from AWS's Nitro Security Module: a COSE_Sign1 message (RFC 9052)
    whose certificate chain ends in AWS's root. It says which program runs in the enclave (the PCRs) and carries
    what that program asked to have attested: here, the id of the lease signing key it made. That is only as good as
    the program, so the answer means something once ``image`` or ``signer`` is one you trust.

    The document is judged at the time it was made, because its certificates are valid for a few hours only while
    it stays true for as long as the key exists: the enclave makes a new key each time it starts.
    """
    try:
        import cryptography.x509  # noqa: F401
    except ImportError:
        raise RuntimeError("checking an attestation needs: pip install 'cryptography>=48'") from None
    try:
        payload, pcrs, attested_at = _read_attestation(document)
    except _BadAttestation as e:
        raise LeaseRejected("the attestation is not valid: %s" % e) from None
    except Exception as e:  # whatever is wrong with it, it proves nothing
        raise LeaseRejected("the attestation is not valid (%s)" % type(e).__name__) from None
    try:
        claim = json.loads(payload["user_data"].decode("utf-8"))
    except (KeyError, AttributeError, ValueError, RecursionError):
        claim = None  # genuine, but made for something else
    kid = base64.urlsafe_b64encode(hashlib.sha256(public_key).digest()).rstrip(b"=").decode("ascii")
    if not isinstance(claim, dict) or claim.get("type") != "retiqo-lease-key" or claim.get("kid") != kid:
        raise LeaseRejected("the attestation is for another key")
    if not any(pcrs[0]):
        raise LeaseRejected("the enclave runs in debug mode, which protects nothing")
    enclave = Enclave(pcrs, attested_at)
    for name, expected, actual in (("image", image, enclave.image), ("signer", signer, enclave.signer)):
        if expected:
            expected = [expected] if isinstance(expected, str) else list(expected)
            if actual not in [value.strip().lower() for value in expected]:
                raise LeaseRejected("the enclave's %s is not the one you expect, but %s" % (name, actual or "none"))
    return enclave


class _BadAttestation(Exception):
    pass


def _read_attestation(document):
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    def need(condition, problem):
        if not condition:
            raise _BadAttestation(problem)

    message = _cbor(document)
    need(isinstance(message, list) and len(message) == 4 and all(isinstance(message[i], bytes) for i in (0, 2, 3)),
         "it is not a COSE_Sign1 message")
    protected, _, body, signature = message
    need(_cbor(protected) == {1: -35} and len(signature) == 96, "it is not signed with ES384")
    payload = _cbor(body)
    need(isinstance(payload, dict) and payload.get("digest") == "SHA384", "its content is not an attestation")
    pcrs, milliseconds, bundle = payload["pcrs"], payload["timestamp"], payload["cabundle"]
    need(isinstance(pcrs, dict) and all(isinstance(i, int) and isinstance(v, bytes) and len(v) == 48
                                        for i, v in pcrs.items()) and 0 in pcrs, "its measurements are unusable")
    need(isinstance(milliseconds, int) and milliseconds > 0, "it has no time")
    need(isinstance(bundle, list) and 1 <= len(bundle) <= 8 and all(isinstance(c, bytes) for c in bundle),
         "it has no certificate chain")

    # The chain: AWS's root, its intermediates, then the certificate of the module that signed.
    need(hashlib.sha256(bundle[0]).hexdigest() == AWS_NITRO_ROOT, "its certificates do not come from AWS Nitro")
    chain = [x509.load_der_x509_certificate(der) for der in bundle + [payload["certificate"]]]
    at = datetime.datetime.fromtimestamp(milliseconds / 1000, datetime.timezone.utc)
    for index, certificate in enumerate(chain):
        need(certificate.not_valid_before_utc <= at <= certificate.not_valid_after_utc,
             "a certificate was not valid when it was made")
        issuer = chain[max(index - 1, 0)]
        constraints = issuer.extensions.get_extension_for_class(x509.BasicConstraints).value
        below = len(chain) - 2 - (index - 1)  # certificates between the issuer and the last one
        need(constraints.ca and (index == 0 or constraints.path_length is None or constraints.path_length >= below),
             "a certificate was issued by one that may not")
        need(isinstance(certificate.public_key(), ec.EllipticCurvePublicKey), "a certificate has another kind of key")
        try:
            certificate.verify_directly_issued_by(issuer)
        except InvalidSignature:
            raise _BadAttestation("its certificate chain is broken") from None

    key = chain[-1].public_key()
    need(isinstance(key.curve, ec.SECP384R1), "it is not signed with ES384")
    signed = b"\x84" + _cbor_bytes(b"Signature1", 3) + _cbor_bytes(protected) + b"\x40" + _cbor_bytes(body)
    try:
        key.verify(encode_dss_signature(int.from_bytes(signature[:48], "big"), int.from_bytes(signature[48:], "big")),
                   signed, ec.ECDSA(hashes.SHA384()))
    except InvalidSignature:
        raise _BadAttestation("its signature is wrong") from None
    return payload, pcrs, milliseconds // 1000


def _cbor_bytes(data, major=2):
    """A CBOR byte string (or text string, major type 3)."""
    n = len(data)
    head = bytes([major << 5 | n]) if n < 24 else (
        bytes([major << 5 | 24, n]) if n < 256 else bytes([major << 5 | 25]) + n.to_bytes(2, "big") if n < 65536
        else bytes([major << 5 | 26]) + n.to_bytes(4, "big"))
    return head + data


def _cbor(data):
    """Decode the part of CBOR (RFC 8949) that attestation documents use. Anything else is refused."""
    def fail():
        raise _BadAttestation("its encoding is broken")

    def take(at, count):
        if count > len(data) - at:
            fail()
        return data[at:at + count], at + count

    def item(at, depth):
        if depth > 8:
            fail()
        first, at = take(at, 1)
        major, value = first[0] >> 5, first[0] & 31
        indefinite = value == 31 and major in (4, 5)
        if major == 7:
            if value in (20, 21, 22):  # false, true, null
                return (False, True, None)[value - 20], at
            fail()
        if 24 <= value <= 27:
            raw, at = take(at, 1 << (value - 24))
            value = int.from_bytes(raw, "big")
        elif value > 27 and not indefinite:
            fail()
        if major == 0:
            return value, at
        if major == 1:
            return -1 - value, at
        if major in (2, 3):
            raw, at = take(at, value)
            return (raw if major == 2 else raw.decode("utf-8")), at
        if major == 6:  # a tag, as COSE messages may have: the value matters
            return item(at, depth + 1)
        out, count = [], 0
        while indefinite or count < value * (major - 3):
            if indefinite and count % (major - 3) == 0 and data[at:at + 1] == b"\xff":
                at += 1
                break
            element, at = item(at, depth + 1)
            out.append(element)
            count += 1
        if major == 4:
            return out, at
        keys = out[::2]
        if any(not isinstance(k, (int, str)) for k in keys) or len(set(keys)) != len(keys):
            fail()
        return dict(zip(keys, out[1::2])), at

    if not isinstance(data, (bytes, bytearray)) or len(data) > 64 * 1024:
        fail()
    data = bytes(data)
    value, end = item(0, 0)
    if end != len(data):
        fail()
    return value


# --- asking the issuer ----------------------------------------------------------------------------


def _issuer(url):
    url = url.rstrip("/") if isinstance(url, str) else ""
    parts = urllib.parse.urlsplit(url)
    local = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    if not (parts.scheme == "https" or local) or not parts.hostname or parts.query or parts.fragment:
        raise ValueError("issuer must be the https URL the principal gave you, "
                         "for example https://gateway.retiqo.ai/<host id>")
    return url


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _get_json(url):
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "retiqo-verify"})
    try:
        with urllib.request.build_opener(_NoRedirects).open(request, timeout=10) as answer:
            data = answer.read(MAX_ANSWER_BYTES + 1)
    except (urllib.error.URLError, OSError) as e:
        raise IssuerUnavailable("could not reach the issuer at %s: %s" % (url.split("?")[0], e)) from None
    try:
        value = json.loads(data.decode("utf-8")) if len(data) <= MAX_ANSWER_BYTES else None
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise IssuerUnavailable("the issuer's answer from %s is not usable" % url.split("?")[0])
    return value


# --- command line ---------------------------------------------------------------------------------


def _utc(seconds):
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(seconds))


def _read_token(source):
    if source == "-":
        text = sys.stdin.read()
    elif source.count(".") == 2 and source.startswith("ey"):
        text = source
    else:
        with open(source, encoding="utf-8") as f:
            text = f.read()
    text = text.strip()
    if text.startswith("{"):
        text = json.loads(text).get("token", "")
    return text


def _show(text):
    """Text from a lease, safe to print on a terminal."""
    return "".join(c if c.isprintable() else "?" for c in str(text))[:200]


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="python -m retiqo.verify", description="Check a RetiQo lease. "
                                     "Exit status: 0 accepted, 1 rejected, 2 could not check.")
    parser.add_argument("lease", help="the token, a file with the token or the lease as JSON, or - for stdin")
    parser.add_argument("--issuer", required=True, help="the issuer URL the principal gave you, not one from the lease")
    parser.add_argument("--intent", help="the intent the action needs")
    parser.add_argument("--scope", help="the scope the action needs, exactly as the agent requested it")
    parser.add_argument("--scope-hash", help="instead of --scope, the hash")
    parser.add_argument("--keys", metavar="FILE", help="the issuer's key set, saved earlier, instead of fetching it")
    parser.add_argument("--live", action="store_true", help="also ask the issuer whether it was used or revoked")
    parser.add_argument("--attested", action="store_true",
                        help="also require that an AWS Nitro enclave vouches for the signing key, and show which")
    parser.add_argument("--image", action="append", metavar="PCR0", help="require this enclave image (repeat for several)")
    parser.add_argument("--signer", action="append", metavar="PCR8", help="require this enclave image signer")
    parser.add_argument("--contract", action="append", metavar="SHA256",
                        help="require that it was issued under the contract with this fingerprint (repeat for several)")
    args = parser.parse_args(argv)
    try:
        keys = None
        if args.keys:
            with open(args.keys, encoding="utf-8") as f:
                keys = json.load(f)
        lease = verify_lease(_read_token(args.lease), issuer=args.issuer, intent=args.intent, scope=args.scope,
                             scope_hash=args.scope_hash, keys=keys, live=args.live,
                             attested=args.attested, image=args.image, signer=args.signer, contract=args.contract)
    except LeaseRejected as e:
        print("REJECTED: %s" % _show(e))
        return 1
    except (OSError, ValueError, RuntimeError) as e:
        print("Could not check the lease: %s" % e, file=sys.stderr)
        return 2
    lines = ["ACCEPTED"]
    for label, value in (("lease", lease.id), ("allows", lease.intent), ("scope hash", lease.scope_hash),
                         ("principal", "%s (%s; name not verified)" % (lease.principal_name or "no name", lease.principal_id)),
                         ("agent", lease.holder), ("execution", lease.execution_id),
                         ("contract", lease.contract_sha256 or "not stated"),
                         ("consensus", lease.consensus_id or "none"), ("uses", lease.max_uses),
                         ("issued", _utc(lease.issued_at)), ("expires", _utc(lease.expires_at)),
                         ("issuer", lease.issuer)):
        lines.append("  %-11s %s" % (label, _show(value)))
    if lease.enclave:
        lines.append("  %-11s by an AWS Nitro enclave at %s" % ("attested", _utc(lease.enclave.attested_at)))
        lines.append("  %-11s %s" % ("image", lease.enclave.image))
        lines.append("  %-11s %s" % ("signer", lease.enclave.signer or "none"))
    unchecked = [name for name, given in (("intent", args.intent), ("scope", args.scope or args.scope_hash),
                                          ("live status", args.live), ("contract", args.contract),
                                          ("where the key is held", lease.enclave),
                                          ("whose enclave it is (--image or --signer)",
                                           args.image or args.signer or not lease.enclave)) if not given]
    if unchecked:
        lines.append("Not checked: %s" % ", ".join(unchecked))
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
