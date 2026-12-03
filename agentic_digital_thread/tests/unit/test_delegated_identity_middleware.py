# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Delegated (on-behalf-of) user identity on the Quick path — app side (ADR-0079).

The query-bridge forwards the interceptor-minted ADR-0049 claim VERBATIM as
``x-adt-identity``. The app is the ONE verifier. Pins:

  * header absent ⇒ the anonymous ``quick-gateway`` identity (today) and NO
    key use;
  * a valid claim ⇒ the delegated subject, a plain user
    (``is_admin``/``is_integrator`` False), ``request.state.delegated`` True;
  * a present-but-unverifiable header (malformed / bad signature / expired /
    public key unreadable) ⇒ 401 with the DISTINCT detail — never the
    shared-identity fallback;
  * the header on a NON-quick path is ignored (normal auth applies);
  * the key is the KMS key named by its alias; its PUBLIC half is fetched
    once (kms:GetPublicKey) and cached, and a fetch failure logs no value
    (audit 04/#4: the app verifies with a public key; nothing it holds can
    be replayed as key material);
  * the key is used ONLY when the app task carries the grant flag
    (``IDENTITY_CLAIM_KEY_READABLE``, set by the compute stack exactly when it
    grants the key); without it no KMS call is made and a present header is
    still refused.

Offline: Cognito and KMS are stubbed; no network.
"""

import logging
import sys
import types

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import agents.auth.middleware as middleware_mod
from agents.auth import delegated_identity as di
from agents.auth import identity_claim as ic
from agents.auth.cognito import TokenValidationError
from agents.auth.middleware import AuthMiddleware
from tests.unit._claim_keys import FakeBoto3, FakeKms, LocalSigner

_TOKEN = "unit-test-gateway-token"  # nosec B105 - test fixture
SIGNER = LocalSigner()
SUB = "delegated-user-42"


class _StubAuth:
    def __init__(self, *a, **k):
        pass

    def validate_token(self, token, id_token=None, **_kwargs):
        raise TokenValidationError("bad token")


@pytest.fixture(autouse=True)
def _fresh_cache():
    di.reset_identity_claim_key_cache()
    yield
    di.reset_identity_claim_key_cache()


@pytest.fixture()
def key_reads(monkeypatch):
    """Stub the verifier lookup; records every use."""
    reads = []

    def _verifier():
        reads.append(1)
        return SIGNER.verifier()

    monkeypatch.setattr(di, "_claim_verifier", _verifier)
    return reads


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(middleware_mod, "CognitoAuth", _StubAuth)
    monkeypatch.setattr(middleware_mod, "get_config",
                        lambda: types.SimpleNamespace(has_cognito=True))
    monkeypatch.delenv("EDGE_AUTH_CLIENT_ID", raising=False)
    monkeypatch.setenv("QUICK_GATEWAY_TOKEN", _TOKEN)
    app = FastAPI()
    app.add_middleware(AuthMiddleware)

    @app.post("/api/ask/async")
    async def ask_async(request: Request):
        return {"who": request.state.user.user_id,
                "username": request.state.user.username,
                "is_admin": request.state.is_admin,
                "is_integrator": request.state.is_integrator,
                "delegated": request.state.delegated}

    @app.get("/api/dashboard")
    async def dashboard():
        return {"cards": []}

    return TestClient(app)


def _headers(claim=None):
    headers = {"x-quick-auth": _TOKEN}
    if claim is not None:
        headers[di.DELEGATED_IDENTITY_HEADER] = claim
    return headers


def test_header_name_is_the_one_shared_constant():
    from agents import query_bridge_server as qbs
    import inspect
    assert di.DELEGATED_IDENTITY_HEADER == "x-adt-identity"
    # the bridge imports the constant — it never spells the header itself
    assert '"x-adt-identity"' not in inspect.getsource(qbs)


def test_absent_header_is_the_anonymous_quick_gateway_identity(client, key_reads):
    body = client.post("/api/ask/async", headers=_headers(), json={}).json()
    assert body == {"who": "quick-gateway", "username": "quick-gateway",
                    "is_admin": False, "is_integrator": False,
                    "delegated": False}
    assert key_reads == []  # no key use on the anonymous path


def test_valid_claim_runs_as_the_delegated_plain_user(client, key_reads):
    claim = ic.mint_claim(SUB, [], SIGNER)
    resp = client.post("/api/ask/async", headers=_headers(claim), json={})
    assert resp.status_code == 200
    assert resp.json() == {"who": SUB, "username": SUB, "is_admin": False,
                           "is_integrator": False, "delegated": True}


@pytest.mark.parametrize("claim_factory", [
    lambda: "not-a-claim",
    lambda: ic.mint_claim(SUB, [], LocalSigner()),
    lambda: ic.mint_claim(SUB, [], SIGNER, now=1_000_000),  # long expired
    lambda: "x.y.z",
], ids=["malformed", "bad-signature", "expired", "three-segments"])
def test_unverifiable_claim_is_401_never_the_shared_identity(
        client, key_reads, claim_factory):
    resp = client.post("/api/ask/async", headers=_headers(claim_factory()), json={})
    assert resp.status_code == 401
    assert resp.json() == {"detail": di.DELEGATED_IDENTITY_REJECTED_DETAIL}


def test_unreadable_public_key_fails_closed_401(client, monkeypatch):
    monkeypatch.setattr(di, "_claim_verifier", lambda: None)
    claim = ic.mint_claim(SUB, [], SIGNER)
    resp = client.post("/api/ask/async", headers=_headers(claim), json={})
    assert resp.status_code == 401
    assert resp.json()["detail"] == di.DELEGATED_IDENTITY_REJECTED_DETAIL


def test_header_without_the_shared_secret_is_still_401_unauthorized(client, key_reads):
    # The claim never ADMITS a request — only x-quick-auth does.
    claim = ic.mint_claim(SUB, [], SIGNER)
    resp = client.post("/api/ask/async",
                       headers={di.DELEGATED_IDENTITY_HEADER: claim}, json={})
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Unauthorized"}
    assert key_reads == []


def test_header_on_a_non_quick_path_is_ignored(client, key_reads):
    claim = ic.mint_claim(SUB, [], SIGNER)
    resp = client.get("/api/dashboard", headers=_headers(claim))
    assert resp.status_code == 401  # normal auth applies; no delegated admit
    assert key_reads == []


#: The flag the compute stack sets on the app task ONLY when its role may use
#: the signing key (spelled literally here so the behaviour tests below fail
#: on code that has no such gate; the constant is pinned to it separately).
_KEY_READABLE_ENV = "IDENTITY_CLAIM_KEY_READABLE"


def test_key_readable_flag_is_the_one_shared_constant():
    assert di.IDENTITY_CLAIM_KEY_READABLE_ENV == _KEY_READABLE_ENV


def _kms(monkeypatch, *, fail=None) -> FakeKms:
    kms = FakeKms(SIGNER, fail=fail)
    monkeypatch.setitem(sys.modules, "boto3", FakeBoto3(kms))
    return kms


def test_no_key_use_when_this_app_is_not_granted_the_key(monkeypatch):
    """Workshop deploy 2026-10-20: the task role may use the key only in the
    delegated-token mode, so on every other deploy a call is AccessDenied in
    CloudTrail. Without the grant flag no KMS call is made, and a present
    claim is still refused (fail closed, never the shared identity)."""
    monkeypatch.delenv(_KEY_READABLE_ENV, raising=False)
    kms = _kms(monkeypatch, fail=RuntimeError("AccessDeniedException"))
    claim = ic.mint_claim(SUB, [], SIGNER)
    assert di._claim_verifier() is None
    assert di.claim_signer() is None
    with pytest.raises(di.DelegatedIdentityRejected):
        di.resolve_delegated_identity({di.DELEGATED_IDENTITY_HEADER: claim})
    assert kms.calls == []


def test_not_granted_is_logged_once_without_values(monkeypatch, caplog):
    monkeypatch.delenv(_KEY_READABLE_ENV, raising=False)
    _kms(monkeypatch)
    with caplog.at_level(logging.INFO, logger=di.logger.name):
        for _ in range(3):
            assert di._claim_verifier() is None
    notes = [r for r in caplog.records if _KEY_READABLE_ENV in r.getMessage()]
    assert len(notes) == 1 and notes[0].levelno == logging.INFO


def test_resolver_fetches_the_public_key_once_by_alias(monkeypatch):
    monkeypatch.setenv(_KEY_READABLE_ENV, "1")
    kms = _kms(monkeypatch)
    claim = ic.mint_claim(SUB, [], SIGNER)
    for _ in range(3):
        assert di.resolve_delegated_identity({di.DELEGATED_IDENTITY_HEADER: claim}) \
            == di.DelegatedIdentity(sub=SUB)
    # Verification is local: one GetPublicKey, never a Sign.
    assert kms.calls == [("get_public_key", ic.IDENTITY_CLAIM_KEY_ALIAS)]


def test_the_app_signer_uses_kms_sign_on_the_alias(monkeypatch):
    """The onboarding agent test mints through claim_signer(): kms:Sign on
    the alias, verifiable with the public key."""
    monkeypatch.setenv(_KEY_READABLE_ENV, "1")
    kms = _kms(monkeypatch)
    claim = ic.mint_claim(SUB, ["integrator"], di.claim_signer())
    assert kms.calls == [("sign", ic.IDENTITY_CLAIM_KEY_ALIAS)]
    assert ic.verify_claim(claim, SIGNER.verifier())["groups"] == ["integrator"]


def test_public_key_fetch_failure_logs_no_value_and_rejects(monkeypatch, caplog):
    monkeypatch.setenv(_KEY_READABLE_ENV, "1")
    _kms(monkeypatch, fail=RuntimeError(f"denied for {SUB}"))
    claim = ic.mint_claim(SUB, [], SIGNER)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(di.DelegatedIdentityRejected):
            di.resolve_delegated_identity({di.DELEGATED_IDENTITY_HEADER: claim})
    assert claim not in caplog.text
    assert SUB not in caplog.text


def test_a_shared_secret_claim_is_rejected(client, key_reads):
    """A claim signed the retired way (HMAC) never verifies here."""
    import hashlib
    import hmac

    good = ic.mint_claim(SUB, [], SIGNER)
    seg = good.split(".")[0]
    mac = hmac.new(b"old-shared-key", seg.encode(), hashlib.sha256).hexdigest()
    resp = client.post("/api/ask/async", headers=_headers(f"{seg}.{mac}"), json={})
    assert resp.status_code == 401
