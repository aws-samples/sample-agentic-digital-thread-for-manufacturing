# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""App-signed user-identity claim — orchestrator → system agents (ADR-0049).

The AgentCore gateway re-authenticates outbound (its targets are OAUTH
CLIENT_CREDENTIALS against the ``adt-m2m`` provider), so the
interactive user's identity does NOT survive the gateway hop natively
(``JWT_PASSTHROUGH`` is rejected for MCP-server targets — see the ADR's
write-probe evidence). Instead, the orchestrator mints a SHORT-LIVED signed
compact claim (subject + groups ONLY, ≤5-minute expiry) and attaches it under
the reserved tool-call argument ``RESERVED_CLAIM_ARG`` on INTERACTIVE turns
only. System-agent runtimes pop the argument before query handling and verify
it here.

Signing is ASYMMETRIC (audit 04/#4): an AWS KMS key with key spec
``ECC_NIST_P256`` and usage ``SIGN_VERIFY`` (``IDENTITY_CLAIM_KEY_ALIAS``,
created by ADTAgentCoreStack). A minter calls ``kms:Sign`` (``KmsClaimSigner``)
and the private key never leaves KMS. A verifier fetches the PUBLIC key once
with ``kms:GetPublicKey`` and checks signatures locally
(``ClaimVerifier``), so a role that can verify claims cannot mint them. Only
the minters' roles hold ``kms:Sign``: the orchestrator runtime, the app (its
onboarding agent test) and the Quick-gateway interceptor Lambda. There is no
shared-secret (HMAC) mode: ``mint_claim`` and ``verify_claim`` refuse a
``str``/``bytes`` key.

Format (compact, deliberately NOT a JWT — no header/alg field to confuse or
downgrade): ``base64url(json_payload) + "." + base64url(signature)``, where
the signature is ECDSA P-256 with SHA-256 (DER-encoded, as KMS returns it)
over the *encoded* payload segment.

Security rules (pinned by unit tests):
- ``verify_claim`` checks the signature BEFORE parsing the payload JSON.
- Expiry is enforced on BOTH sides: minting clamps the TTL to
  ``MAX_CLAIM_TTL_S`` and verification rejects any claim whose lifetime
  (``exp - iat``) exceeds it.
- Verification failures raise TYPED errors (``ClaimFormatError`` /
  ``ClaimSignatureError`` / ``ClaimExpiredError``, all subclasses of
  ``ClaimVerificationError``) so callers can distinguish causes WITHOUT
  inspecting claim contents.
- NEVER log claim contents or tokens (R4 discipline — same as
  ``auth/forwarding.py``). This module performs no logging at all.

Stdlib only at import; ``boto3`` (signing, public-key fetch) and
``cryptography`` (verification) are imported where used, so the staged copy
in the interceptor Lambda, which only signs, needs neither at import.
"""

from __future__ import annotations

import base64
import binascii
import json
import threading
import time
from typing import Any, Callable, Optional

# Reserved tool-call argument name the orchestrator attaches the claim under and
# system-agent runtimes ALWAYS pop before query handling (even with enforcement
# disabled — external callers must not be able to smuggle it through).
RESERVED_CLAIM_ARG = "_adt_identity"

# Hard ceiling on claim lifetime (seconds). Minting clamps to this; verification
# rejects anything longer — a claim is a per-tool-call artifact, not a session.
MAX_CLAIM_TTL_S = 300  # 5 minutes

#: Alias of the KMS signing key (ADTAgentCoreStack). The app and the
#: Quick-gateway interceptor name the key by this alias; the runtimes get its
#: ARN through their env (SYSTEM_IDENTITY_CLAIM_SECRET_ARN, a historical name
#: kept by the runtime env contract). ONE spelling; pinned against the stack.
IDENTITY_CLAIM_KEY_ALIAS = "alias/adt-identity-claim"

#: The one signing algorithm (KMS SigningAlgorithm name).
SIGNING_ALGORITHM = "ECDSA_SHA_256"

#: The one key spec the verifier accepts from KMS GetPublicKey.
KEY_SPEC = "ECC_NIST_P256"


class ClaimVerificationError(Exception):
    """Base class for every claim-verification failure (typed, content-free)."""


class ClaimFormatError(ClaimVerificationError):
    """The claim is not a structurally valid compact token."""


class ClaimSignatureError(ClaimVerificationError):
    """The claim's signature does not verify against the provided public key."""


class ClaimExpiredError(ClaimVerificationError):
    """The claim's signature is valid but it is expired (or over-long-lived)."""


class ClaimKeyError(Exception):
    """The signing key cannot be used: unreadable, or not an ECC_NIST_P256
    SIGN_VERIFY key. Content-free; callers treat it as "no key"."""


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _refuse_symmetric(key: Any, role: str) -> None:
    """A str/bytes key is a leftover of the retired HMAC mode: refuse it."""
    if isinstance(key, (str, bytes, bytearray)):
        raise TypeError(
            f"identity claims are signed with the KMS key {IDENTITY_CLAIM_KEY_ALIAS}; "
            f"a shared-secret {role} is no longer accepted")


class KmsClaimSigner:
    """Signs claim payloads with ``kms:Sign`` (ECDSA_SHA_256, RAW message).

    ``key_id`` is the key ARN or ``IDENTITY_CLAIM_KEY_ALIAS``. ``client`` is
    injectable for tests; otherwise a ``kms`` client is made on first use.
    A KMS failure raises ``ClaimKeyError`` (no detail)."""

    def __init__(self, key_id: str, client: Any = None):
        if not key_id or not isinstance(key_id, str):
            raise ValueError("KmsClaimSigner requires a key id")
        self.key_id = key_id
        self._client = client

    def sign(self, message: bytes) -> bytes:
        if self._client is None:
            import boto3  # lazy: only a minting process reaches here
            self._client = boto3.client("kms")
        try:
            resp = self._client.sign(KeyId=self.key_id, Message=message,
                                     MessageType="RAW", SigningAlgorithm=SIGNING_ALGORITHM)
        except Exception as exc:  # noqa: BLE001 - typed, value-free
            raise ClaimKeyError(type(exc).__name__) from None
        signature = resp.get("Signature") if isinstance(resp, dict) else None
        if not signature:
            raise ClaimKeyError("empty signature")
        return bytes(signature)


class ClaimVerifier:
    """Verifies claim signatures locally with the key's PUBLIC half.

    Built from the DER ``SubjectPublicKeyInfo`` KMS GetPublicKey returns
    (``from_public_key_der``) or fetched by key id (``from_kms``). Holds no
    secret: a process with only this object cannot mint a claim."""

    def __init__(self, public_key: Any):
        self._public_key = public_key

    @classmethod
    def from_public_key_der(cls, der: bytes) -> "ClaimVerifier":
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        try:
            key = serialization.load_der_public_key(bytes(der))
        except (ValueError, TypeError):
            raise ClaimKeyError("public key is not DER SubjectPublicKeyInfo") from None
        if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1":
            raise ClaimKeyError("public key is not ECC_NIST_P256")
        return cls(key)

    @classmethod
    def from_kms(cls, key_id: str, client: Any = None) -> "ClaimVerifier":
        """``kms:GetPublicKey`` for ``key_id``; refuses any key that is not an
        ECC_NIST_P256 SIGN_VERIFY key offering ECDSA_SHA_256."""
        if client is None:
            import boto3  # lazy: only a verifying process reaches here
            client = boto3.client("kms")
        try:
            resp = client.get_public_key(KeyId=key_id)
        except Exception as exc:  # noqa: BLE001 - typed, value-free
            raise ClaimKeyError(type(exc).__name__) from None
        if (resp.get("KeySpec") != KEY_SPEC or resp.get("KeyUsage") != "SIGN_VERIFY"
                or SIGNING_ALGORITHM not in (resp.get("SigningAlgorithms") or [])):
            raise ClaimKeyError("not an ECC_NIST_P256 SIGN_VERIFY key")
        return cls.from_public_key_der(resp["PublicKey"])

    def verify(self, message: bytes, signature: bytes) -> bool:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec

        try:
            self._public_key.verify(bytes(signature), message, ec.ECDSA(hashes.SHA256()))
        except (InvalidSignature, ValueError, TypeError):
            return False
        return True


_verifier_cache: dict[str, ClaimVerifier] = {}
_verifier_lock = threading.Lock()


def verifier_for(key_id: str, *, fetch: "Callable[[str], ClaimVerifier] | None" = None) -> ClaimVerifier:
    """The process-wide cached verifier for ``key_id`` (public key fetched
    once; a failed fetch is not cached and raises ``ClaimKeyError``)."""
    if not key_id:
        raise ClaimKeyError("no key id")
    with _verifier_lock:
        cached = _verifier_cache.get(key_id)
    if cached is not None:
        return cached
    verifier = (fetch or ClaimVerifier.from_kms)(key_id)
    with _verifier_lock:
        _verifier_cache[key_id] = verifier
    return verifier


def reset_verifier_cache() -> None:
    """Forget cached public keys (tests + key replacement)."""
    with _verifier_lock:
        _verifier_cache.clear()


def mint_claim(
    sub: str,
    groups: "list[str] | tuple[str, ...] | None",
    signer: Any,
    *,
    ttl_s: int = MAX_CLAIM_TTL_S,
    now: "float | None" = None,
) -> str:
    """Mint a signed compact identity claim for ``sub`` with ``groups``.

    ``signer`` has ``sign(message: bytes) -> bytes`` (``KmsClaimSigner``).
    ``ttl_s`` is clamped into ``[1, MAX_CLAIM_TTL_S]`` — a claim can never be
    minted with more than a 5-minute lifetime. ``now`` is injectable for tests
    only. Raises ``ValueError`` on an empty subject or a missing signer,
    ``TypeError`` on a shared-secret key, and ``ClaimKeyError`` when KMS
    refuses the signature.
    """
    if not sub or not isinstance(sub, str):
        raise ValueError("mint_claim requires a non-empty string subject")
    _refuse_symmetric(signer, "signing key")
    if signer is None or not callable(getattr(signer, "sign", None)):
        raise ValueError("mint_claim requires a signer")
    issued_at = int(now if now is not None else time.time())
    ttl = max(1, min(int(ttl_s), MAX_CLAIM_TTL_S))
    payload = {
        # sub + groups ONLY (no other PII beyond the subject — ADR-0049).
        "sub": sub,
        "groups": [str(g) for g in (groups or [])],
        "iat": issued_at,
        "exp": issued_at + ttl,
    }
    payload_segment = _b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signature = signer.sign(payload_segment.encode("ascii"))
    return f"{payload_segment}.{_b64url_encode(signature)}"


def _token_segments(token: str) -> "tuple[str, str]":
    """Split ``token`` into (payload_segment, signature_segment) or raise.

    Structural gate for ``verify_claim``: non-string / wrong dot count / empty
    segments / non-ASCII all raise ``ClaimFormatError``. The ASCII check is part
    of the typed-error contract — without it, a non-ASCII segment would escape
    as an untyped encoding error on an externally reachable verification path.
    """
    if not isinstance(token, str) or token.count(".") != 1:
        raise ClaimFormatError("identity claim is not a two-segment compact token")
    if not token.isascii():
        raise ClaimFormatError("identity claim contains non-ASCII characters")
    payload_segment, signature_segment = token.split(".", 1)
    if not payload_segment or not signature_segment:
        raise ClaimFormatError("identity claim has an empty segment")
    return payload_segment, signature_segment


def verify_claim(
    token: str,
    verifier: Any,
    *,
    now: "float | None" = None,
) -> dict:
    """Verify ``token`` and return its payload dict ``{sub, groups, iat, exp}``.

    ``verifier`` has ``verify(message: bytes, signature: bytes) -> bool``
    (``ClaimVerifier``; a shared-secret key raises ``TypeError``).
    Raises a TYPED ``ClaimVerificationError`` subclass: ``ClaimFormatError``
    (bad structure/JSON/schema, incl. non-ASCII segments), ``ClaimSignatureError``
    (no verifier, or the ECDSA signature does not verify — checked BEFORE the
    payload is parsed), ``ClaimExpiredError`` (past ``exp``, lifetime over
    ``MAX_CLAIM_TTL_S``, or future-dated ``iat``). Error messages never
    include claim contents.
    """
    _refuse_symmetric(verifier, "verification key")
    if verifier is None or not callable(getattr(verifier, "verify", None)):
        raise ClaimSignatureError("no public key available to verify the claim")
    payload_segment, signature_segment = _token_segments(token)
    try:
        signature = _b64url_decode(signature_segment)
    except (ValueError, binascii.Error):
        raise ClaimFormatError("identity claim signature is not base64url") from None
    if not verifier.verify(payload_segment.encode("ascii"), signature):
        raise ClaimSignatureError("identity claim signature does not verify")
    return _checked_payload(payload_segment, now)


def _checked_payload(payload_segment: str, now: "float | None") -> dict:
    """The verified payload segment, schema- and lifetime-checked."""
    try:
        payload = json.loads(_b64url_decode(payload_segment).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise ClaimFormatError("identity claim payload is not valid JSON")
    if not isinstance(payload, dict):
        raise ClaimFormatError("identity claim payload is not an object")
    sub = payload.get("sub")
    groups = payload.get("groups")
    iat = payload.get("iat")
    exp = payload.get("exp")
    valid_schema = (
        isinstance(sub, str) and sub and isinstance(groups, list)
        and all(isinstance(g, str) for g in groups)
        and isinstance(iat, int) and isinstance(exp, int)
    )
    if not valid_schema:
        raise ClaimFormatError("identity claim payload has an invalid schema")
    current = now if now is not None else time.time()
    if exp <= current:
        raise ClaimExpiredError("identity claim is expired")
    if exp - iat > MAX_CLAIM_TTL_S:
        raise ClaimExpiredError("identity claim lifetime exceeds the 5-minute ceiling")
    if iat > current + 60:  # small skew allowance; beyond that it is bogus
        raise ClaimExpiredError("identity claim is future-dated")
    return {"sub": sub, "groups": groups, "iat": iat, "exp": exp}


def identity_from_access_token(access_token: str) -> "Optional[tuple[str, list[str]]]":
    """Best-effort ``(sub, groups)`` extraction from a Cognito access-token JWT.

    The orchestrator holds the interactive user's ``adt-app`` access token
    (already validated upstream by the app's auth middleware and accepted by the
    gateway's CUSTOM_JWT authorizer on this very turn), so the payload segment is
    decoded WITHOUT signature verification here — this function only re-packages
    ``sub`` + ``cognito:groups`` into the app-signed claim, whose own KMS
    signature is the integrity boundary the system agents verify. Returns ``None`` when the token
    is not a decodable JWT or carries no subject (the caller then attaches no
    claim). Never logs the token (R4).
    """
    if not access_token or not isinstance(access_token, str):
        return None
    parts = access_token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload: Any = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    if not isinstance(payload, dict):
        return None
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub:
        return None
    raw_groups = payload.get("cognito:groups") or []
    groups = [str(g) for g in raw_groups] if isinstance(raw_groups, list) else []
    return sub, groups
