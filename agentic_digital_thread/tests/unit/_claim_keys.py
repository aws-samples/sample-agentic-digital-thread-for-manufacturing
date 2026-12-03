# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Offline stand-ins for the identity-claim KMS key (audit 04/#4).

``LocalSigner`` signs like ``kms:Sign`` (ECDSA P-256 / SHA-256, DER), and
``FakeKms`` answers ``sign`` and ``get_public_key`` for one such key, so a
test can run the real ``identity_claim`` mint and verify paths with no AWS.
"""
from __future__ import annotations

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from agents.auth import identity_claim


class LocalSigner:
    """kms:Sign stand-in for one fresh P-256 key."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())

    def sign(self, message: bytes) -> bytes:
        return self.key.sign(message, ec.ECDSA(hashes.SHA256()))

    def public_der(self) -> bytes:
        return self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)

    def verifier(self) -> identity_claim.ClaimVerifier:
        return identity_claim.ClaimVerifier.from_public_key_der(self.public_der())


class FakeKms:
    """A boto3 ``kms`` client stand-in for one ECC_NIST_P256 key."""

    def __init__(self, signer: LocalSigner | None = None, *, fail: Exception | None = None):
        self.signer = signer or LocalSigner()
        self.fail = fail
        self.calls: list[tuple[str, str]] = []

    def sign(self, *, KeyId, Message, MessageType, SigningAlgorithm):
        self.calls.append(("sign", KeyId))
        if self.fail is not None:
            raise self.fail
        assert (MessageType, SigningAlgorithm) == ("RAW", "ECDSA_SHA_256")
        return {"Signature": self.signer.sign(Message), "SigningAlgorithm": SigningAlgorithm}

    def get_public_key(self, *, KeyId):
        self.calls.append(("get_public_key", KeyId))
        if self.fail is not None:
            raise self.fail
        return {"KeyId": KeyId, "PublicKey": self.signer.public_der(),
                "KeySpec": "ECC_NIST_P256", "KeyUsage": "SIGN_VERIFY",
                "SigningAlgorithms": ["ECDSA_SHA_256"]}


class FakeBoto3:
    """``boto3`` module stand-in whose ``client("kms")`` is one FakeKms."""

    def __init__(self, kms: FakeKms):
        self.kms = kms
        self.services: list[str] = []

    def client(self, service, *args, **kwargs):
        self.services.append(service)
        assert service == "kms", service
        return self.kms
