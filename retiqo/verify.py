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

The format is described in LEASE_SPEC.md, section 7.
"""

import base64
import binascii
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

__all__ = ["verify_lease", "fetch_keys", "live_status", "scope_hash", "VerifiedLease", "LeaseRejected",
           "IssuerUnavailable"]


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

    def __repr__(self):
        return "VerifiedLease(id=%r, intent=%r, holder=%r)" % (self.id, self.intent, self.holder)


def verify_lease(token, *, issuer, intent, scope=None, scope_hash=None, keys=None, live=False, leeway=30,
                 now=None):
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
    """
    issuer = _issuer(issuer)
    header, claims, signed, signature = _parse(token)
    if header.get("alg") != ALGORITHM or header.get("typ") != TOKEN_TYPE or "crit" in header:
        raise LeaseRejected("this is not a RetiQo lease token (header %s)" % json.dumps(header)[:200])
    if claims.get("iss") != issuer:
        raise LeaseRejected("the lease was issued by %r, not by the issuer you trust (%s)" % (claims.get("iss"), issuer))

    _check_signature(_find_key(keys if keys is not None else fetch_keys(issuer), header.get("kid")), signed, signature)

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
    if live:
        status = live_status(lease)
        if status != "valid":
            raise LeaseRejected("the issuer says the lease is %s" % status)
    return lease


def fetch_keys(issuer):
    """The issuer's published key set. Keep it for a few minutes at most, so that a rotated key is noticed."""
    return _get_json(_issuer(issuer) + "/.well-known/jwks.json")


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
    args = parser.parse_args(argv)
    try:
        keys = None
        if args.keys:
            with open(args.keys, encoding="utf-8") as f:
                keys = json.load(f)
        lease = verify_lease(_read_token(args.lease), issuer=args.issuer, intent=args.intent, scope=args.scope,
                             scope_hash=args.scope_hash, keys=keys, live=args.live)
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
                         ("consensus", lease.consensus_id or "none"), ("uses", lease.max_uses),
                         ("issued", _utc(lease.issued_at)), ("expires", _utc(lease.expires_at)),
                         ("issuer", lease.issuer)):
        lines.append("  %-11s %s" % (label, _show(value)))
    unchecked = [name for name, given in (("intent", args.intent), ("scope", args.scope or args.scope_hash),
                                          ("live status", args.live)) if not given]
    if unchecked:
        lines.append("Not checked: %s" % ", ".join(unchecked))
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
