# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The KMS key that signs the ADR-0049 identity claims (audit 04/#4).

An asymmetric key (``ECC_NIST_P256``, ``SIGN_VERIFY``) in ADTAgentCoreStack.
The minters' roles get ``kms:Sign``; the verifiers' roles only
``kms:GetPublicKey`` and check signatures locally
(``agents/auth/identity_claim.py``), so a runtime that verifies claims cannot
mint one. It replaces the shared HMAC secret ``adt/identity-claim-key`` that
every runtime could read.

The key policy is CDK's default (the account root may delegate to IAM), and
each grant is an identity-policy statement naming this key's ARN. An
asymmetric key cannot rotate its key material; a new key means a new ARN,
which the runtimes pick up at the next deploy (deploy.sh refreshes their env).
"""
from __future__ import annotations

from aws_cdk import Duration, RemovalPolicy, aws_kms as kms
from constructs import Construct

#: The key's alias. MUST equal agents/auth/identity_claim.py::
#: IDENTITY_CLAIM_KEY_ALIAS (pinned by test; the stacks package cannot import
#: the app package). The app and the interceptor name the key by it.
IDENTITY_CLAIM_KEY_ALIAS = "alias/adt-identity-claim"

#: The former HMAC secret's name: no role reads it; deploy.sh and cleanup.sh
#: schedule it for deletion where an earlier deploy created it.
LEGACY_IDENTITY_CLAIM_SECRET_NAME = "adt/identity-claim-key"  # nosec B105 - a secret NAME, not a value


def create_identity_claim_key(scope: Construct) -> kms.Key:
    return kms.Key(
        scope, "IdentityClaimKey",
        alias=IDENTITY_CLAIM_KEY_ALIAS,
        description="ADT identity-claim signing key (ADR-0049): orchestrator, app and "
                    "Quick interceptor sign; system agents verify with the public key",
        key_spec=kms.KeySpec.ECC_NIST_P256,
        key_usage=kms.KeyUsage.SIGN_VERIFY,
        removal_policy=RemovalPolicy.DESTROY,
        pending_window=Duration.days(7),
    )
