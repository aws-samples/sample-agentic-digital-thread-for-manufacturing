# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""agents.auth.identity_claim — mint/verify unit tests (ADR-0049, audit 04/#4).

Offline. A local ECDSA P-256 key stands in for the KMS key: ``LocalSigner``
returns the same DER signature ``kms:Sign`` returns, and the verifier is built
from the DER public key ``kms:GetPublicKey`` returns. Pins the compact-claim
contract: roundtrip, ≤5-minute expiry (mint clamp AND verify ceiling),
tamper/wrong-key rejection via TYPED errors, the sub+groups-only payload, the
refusal of any shared-secret (HMAC) key, the KMS call shapes, and that the
module performs no logging at all.
"""
from __future__ import annotations

import base64
import inspect
import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from agents.auth import identity_claim as ic


class LocalSigner:
    """kms:Sign stand-in: ECDSA P-256 / SHA-256, DER signature."""

    def __init__(self, key=None):
        self.key = key or ec.generate_private_key(ec.SECP256R1())

    def sign(self, message: bytes) -> bytes:
        return self.key.sign(message, ec.ECDSA(hashes.SHA256()))

    def public_der(self) -> bytes:
        return self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)

    def verifier(self) -> ic.ClaimVerifier:
        return ic.ClaimVerifier.from_public_key_der(self.public_der())


SIGNER = LocalSigner()
VERIFIER = SIGNER.verifier()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _forge(payload: dict, signer: LocalSigner = SIGNER) -> str:
    """Hand-craft a claim (bypassing mint_claim's clamps) signed by ``signer``."""
    seg = _b64url(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    return f"{seg}.{_b64url(signer.sign(seg.encode()))}"


# --------------------------------------------------------------------------- #
# roundtrip + payload shape
# --------------------------------------------------------------------------- #
def test_mint_verify_roundtrip():
    token = ic.mint_claim("user-sub-123", ["ops", "quality"], SIGNER, now=1_000_000)
    claims = ic.verify_claim(token, VERIFIER, now=1_000_010)
    assert claims["sub"] == "user-sub-123"
    assert claims["groups"] == ["ops", "quality"]
    assert claims["iat"] == 1_000_000
    assert claims["exp"] == 1_000_000 + ic.MAX_CLAIM_TTL_S


def test_payload_is_sub_and_groups_only():
    """ADR-0049: sub + groups + timestamps — no other PII fields."""
    token = ic.mint_claim("s", ["g"], SIGNER, now=1_000_000)
    payload_seg = token.split(".")[0]
    padded = payload_seg + "=" * (-len(payload_seg) % 4)
    payload = json.loads(base64.urlsafe_b64decode(padded))
    assert set(payload.keys()) == {"sub", "groups", "iat", "exp"}


def test_groups_default_empty():
    token = ic.mint_claim("s", None, SIGNER, now=1_000_000)
    assert ic.verify_claim(token, VERIFIER, now=1_000_001)["groups"] == []


# --------------------------------------------------------------------------- #
# expiry — mint clamp AND verify ceiling (≤ 5 minutes, both sides)
# --------------------------------------------------------------------------- #
def test_mint_clamps_ttl_to_five_minutes():
    token = ic.mint_claim("s", [], SIGNER, ttl_s=99_999, now=1_000_000)
    claims = ic.verify_claim(token, VERIFIER, now=1_000_001)
    assert claims["exp"] - claims["iat"] == ic.MAX_CLAIM_TTL_S == 300


def test_expired_claim_raises_typed_error():
    token = ic.mint_claim("s", [], SIGNER, now=1_000_000)
    with pytest.raises(ic.ClaimExpiredError):
        ic.verify_claim(token, VERIFIER, now=1_000_000 + 301)
    with pytest.raises(ic.ClaimVerificationError):
        ic.verify_claim(token, VERIFIER, now=1_000_000 + 301)


def test_verify_rejects_overlong_lifetime_even_with_valid_signature():
    """A minter cannot produce long-lived claims this code honors."""
    forged = _forge({"sub": "s", "groups": [], "iat": 1_000_000, "exp": 1_000_000 + 86_400})
    with pytest.raises(ic.ClaimExpiredError):
        ic.verify_claim(forged, VERIFIER, now=1_000_010)


def test_verify_rejects_future_dated_claim():
    forged = _forge({"sub": "s", "groups": [], "iat": 1_000_500, "exp": 1_000_700})
    with pytest.raises(ic.ClaimExpiredError):
        ic.verify_claim(forged, VERIFIER, now=1_000_000)


# --------------------------------------------------------------------------- #
# tamper / wrong key / garbage — typed rejections
# --------------------------------------------------------------------------- #
def test_tampered_payload_rejected():
    token = ic.mint_claim("s", ["viewer"], SIGNER, now=1_000_000)
    _payload_seg, sig = token.split(".")
    evil_seg = _b64url(
        json.dumps(
            {"sub": "s", "groups": ["admin"], "iat": 1_000_000, "exp": 1_000_300},
            separators=(",", ":"), sort_keys=True,
        ).encode()
    )
    with pytest.raises(ic.ClaimSignatureError):
        ic.verify_claim(f"{evil_seg}.{sig}", VERIFIER, now=1_000_001)


def test_claim_from_another_key_rejected():
    token = ic.mint_claim("s", [], LocalSigner(), now=1_000_000)
    with pytest.raises(ic.ClaimSignatureError):
        ic.verify_claim(token, VERIFIER, now=1_000_001)


@pytest.mark.parametrize(
    "garbage",
    [
        "", "no-dot-here", "a.b.c", ".", "onlypayload.", ".onlysig", None, 42,
        # Non-ASCII segments MUST be a typed ClaimFormatError, never an untyped
        # escape on the externally reachable authz path.
        "x.sïg",
        "pä.sig",
        "ünïcode.évérywhere",
        "e30.not*base64",
    ],
)
def test_garbage_tokens_raise_typed_errors(garbage):
    with pytest.raises((ic.ClaimFormatError, ic.ClaimSignatureError)):
        ic.verify_claim(garbage, VERIFIER)  # type: ignore[arg-type]


def test_valid_signature_but_bad_schema_rejected():
    forged = _forge({"sub": "", "groups": "not-a-list", "iat": "x", "exp": None})
    with pytest.raises(ic.ClaimFormatError):
        ic.verify_claim(forged, VERIFIER, now=1_000_000)


def test_missing_signer_or_verifier_rejected():
    with pytest.raises(ValueError):
        ic.mint_claim("s", [], None)
    token = ic.mint_claim("s", [], SIGNER, now=1_000_000)
    with pytest.raises(ic.ClaimSignatureError):
        ic.verify_claim(token, None, now=1_000_001)


def test_empty_subject_rejected_at_mint():
    with pytest.raises(ValueError):
        ic.mint_claim("", ["g"], SIGNER)


# --------------------------------------------------------------------------- #
# no shared-secret mode (audit 04/#4)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("secret", ["a-shared-hmac-key", b"bytes-key"])
def test_a_shared_secret_is_refused_on_both_sides(secret):
    with pytest.raises(TypeError, match="no longer accepted"):
        ic.mint_claim("s", [], secret)
    token = ic.mint_claim("s", [], SIGNER, now=1_000_000)
    with pytest.raises(TypeError, match="no longer accepted"):
        ic.verify_claim(token, secret, now=1_000_001)


def test_an_hmac_claim_does_not_verify():
    """A claim signed the retired way (HMAC-SHA256 over the payload segment)
    is refused by the public-key verifier."""
    import hashlib
    import hmac

    seg = _b64url(json.dumps({"sub": "s", "groups": ["Admin"], "iat": 1_000_000,
                              "exp": 1_000_300}, separators=(",", ":"), sort_keys=True).encode())
    mac = hmac.new(b"old-shared-key", seg.encode(), hashlib.sha256).digest()
    with pytest.raises(ic.ClaimSignatureError):
        ic.verify_claim(f"{seg}.{_b64url(mac)}", VERIFIER, now=1_000_001)


def test_a_verifier_cannot_mint():
    """Verifying needs the public key only; the verifier has no sign()."""
    assert not hasattr(VERIFIER, "sign")
    with pytest.raises(ValueError):
        ic.mint_claim("s", [], VERIFIER)


# --------------------------------------------------------------------------- #
# KMS call shapes
# --------------------------------------------------------------------------- #
class _FakeKms:
    def __init__(self, signer: LocalSigner, key_spec="ECC_NIST_P256", usage="SIGN_VERIFY"):
        self.signer, self.key_spec, self.usage = signer, key_spec, usage
        self.sign_calls: list[dict] = []
        self.public_key_calls: list[str] = []

    def sign(self, **kwargs):
        self.sign_calls.append(kwargs)
        return {"Signature": self.signer.sign(kwargs["Message"]),
                "SigningAlgorithm": kwargs["SigningAlgorithm"]}

    def get_public_key(self, KeyId):
        self.public_key_calls.append(KeyId)
        return {"KeyId": KeyId, "PublicKey": self.signer.public_der(), "KeySpec": self.key_spec,
                "KeyUsage": self.usage, "SigningAlgorithms": ["ECDSA_SHA_256"]}


def test_kms_signer_sends_a_raw_ecdsa_sha256_sign():
    kms = _FakeKms(SIGNER)
    token = ic.mint_claim("s", ["g"], ic.KmsClaimSigner("alias/adt-identity-claim", client=kms),
                          now=1_000_000)
    (call,) = kms.sign_calls
    assert call["KeyId"] == "alias/adt-identity-claim"
    assert (call["MessageType"], call["SigningAlgorithm"]) == ("RAW", "ECDSA_SHA_256")
    assert call["Message"] == token.split(".")[0].encode()
    assert ic.verify_claim(token, VERIFIER, now=1_000_001)["sub"] == "s"


def test_kms_sign_failure_is_a_typed_key_error():
    class _Refusing:
        def sign(self, **_):
            raise RuntimeError("AccessDeniedException: secret detail")

    with pytest.raises(ic.ClaimKeyError) as info:
        ic.mint_claim("s", [], ic.KmsClaimSigner("k", client=_Refusing()))
    assert "secret detail" not in str(info.value)


def test_verifier_from_kms_checks_the_key_type():
    assert ic.ClaimVerifier.from_kms("k", client=_FakeKms(SIGNER)).verify(
        b"m", SIGNER.sign(b"m"))
    for bad in (_FakeKms(SIGNER, key_spec="RSA_2048"), _FakeKms(SIGNER, usage="ENCRYPT_DECRYPT")):
        with pytest.raises(ic.ClaimKeyError):
            ic.ClaimVerifier.from_kms("k", client=bad)


def test_a_non_p256_public_key_is_refused():
    other = ec.generate_private_key(ec.SECP384R1()).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    with pytest.raises(ic.ClaimKeyError):
        ic.ClaimVerifier.from_public_key_der(other)


def test_verifier_for_fetches_the_public_key_once():
    ic.reset_verifier_cache()
    kms = _FakeKms(SIGNER)
    try:
        fetch = lambda key_id: ic.ClaimVerifier.from_kms(key_id, client=kms)  # noqa: E731
        assert ic.verifier_for("k1", fetch=fetch) is ic.verifier_for("k1", fetch=fetch)
        assert kms.public_key_calls == ["k1"]
    finally:
        ic.reset_verifier_cache()


def test_the_alias_matches_the_stack():
    """The stacks package cannot be imported here (aws_cdk); read its constant."""
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[3] / "stacks" / "_identity_claim_key.py").read_text()
    (value,) = [node.value.value for node in ast.parse(source).body
                if isinstance(node, ast.Assign)
                and any(getattr(t, "id", "") == "IDENTITY_CLAIM_KEY_ALIAS" for t in node.targets)]
    assert ic.IDENTITY_CLAIM_KEY_ALIAS == value


# --------------------------------------------------------------------------- #
# implementation pins: signature before parse, no logging
# --------------------------------------------------------------------------- #
def test_signature_is_checked_before_the_payload_is_parsed():
    src = inspect.getsource(ic.verify_claim)
    assert src.index("verifier.verify(") < src.index("_checked_payload(")
    assert "json.loads(" in inspect.getsource(ic._checked_payload)


def test_module_never_logs():
    """R4 discipline: claim contents must never be loggable from this module."""
    src = inspect.getsource(ic)
    assert "getLogger" not in src
    assert "logger." not in src


# --------------------------------------------------------------------------- #
# identity_from_access_token — Cognito access-token extraction
# --------------------------------------------------------------------------- #
def _fake_jwt(payload: dict) -> str:
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    body = _b64url(json.dumps(payload).encode())
    return f"{header}.{body}.fakesig"


def test_identity_from_access_token_extracts_sub_and_groups():
    token = _fake_jwt({"sub": "u-1", "cognito:groups": ["ops", "eng"], "scope": "x"})
    assert ic.identity_from_access_token(token) == ("u-1", ["ops", "eng"])


def test_identity_from_access_token_no_groups():
    token = _fake_jwt({"sub": "u-1"})
    assert ic.identity_from_access_token(token) == ("u-1", [])


@pytest.mark.parametrize(
    "bad",
    [None, "", "not-a-jwt", "a.b", "a.!!!.c", _b64url(b"x") + ".e30.s"],
)
def test_identity_from_access_token_garbage_returns_none(bad):
    assert ic.identity_from_access_token(bad) is None  # type: ignore[arg-type]


def test_identity_from_access_token_missing_sub_returns_none():
    assert ic.identity_from_access_token(_fake_jwt({"cognito:groups": ["g"]})) is None
