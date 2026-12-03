# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Security response headers on every ADT app behavior (audit 04/#7, 05/#5)
and the per-IP rate limit on /api/auth/* (audit 04/#8).

The app distribution sent no security headers on /api/*, /health and
/js/vendor/*, and none at all with edge auth off (the workshop default), and
its only CSP was report-only. Every behavior now carries a response headers
policy with HSTS, nosniff, referrer and framing headers and an ENFORCING CSP
(stage 1: img-src 'self' data:, frame-ancestors 'self', script-src keeps
'unsafe-inline' for the sandboxed srcdoc charts). The i3X explorer keeps its
own meta CSP, so its behavior gets the headers without one.
"""
from __future__ import annotations

import json

import pytest

from _app_synth import synth_app
from stacks._app_security_headers import APP_CONTENT_SECURITY_POLICY, I3X_EXPLORER_PATH
from stacks._edge_auth import AUTH_RATE_LIMIT_PATH_PREFIX, AUTH_RATE_LIMIT_RULE_NAME


@pytest.fixture(scope="module", params=["edge_on", "edge_off_workshop"])
def compute(request, tmp_path_factory) -> dict:
    context = ({"edge_auth": "true"} if request.param == "edge_on"
               else {"with_workshop": "true", "with_seed": "true", "with_simulator": "true"})
    return synth_app(tmp_path_factory.mktemp(request.param), context)["ADTComputeStack"]


def _of_type(template: dict, cfn_type: str) -> dict:
    return {lid: r for lid, r in template["Resources"].items() if r["Type"] == cfn_type}


def _behaviors(template: dict) -> dict:
    (dist,) = _of_type(template, "AWS::CloudFront::Distribution").values()
    config = dist["Properties"]["DistributionConfig"]
    return {"default": config["DefaultCacheBehavior"],
            **{b["PathPattern"]: b for b in config.get("CacheBehaviors", [])}}


def _policy_config(template: dict, behavior: dict) -> dict:
    ref = behavior["ResponseHeadersPolicyId"]["Ref"]
    return template["Resources"][ref]["Properties"]["ResponseHeadersPolicyConfig"]


def test_every_behavior_has_a_response_headers_policy(compute):
    behaviors = _behaviors(compute)
    assert "default" in behaviors and I3X_EXPLORER_PATH in behaviors
    for name, behavior in behaviors.items():
        assert "ResponseHeadersPolicyId" in behavior, name


def test_the_headers_are_hsts_nosniff_referrer_and_framing(compute):
    for name, behavior in _behaviors(compute).items():
        security = _policy_config(compute, behavior)["SecurityHeadersConfig"]
        hsts = security["StrictTransportSecurity"]
        assert hsts["AccessControlMaxAgeSec"] >= 31_536_000 and hsts["IncludeSubdomains"], name
        assert security["ContentTypeOptions"]["Override"] is True, name
        assert security["ReferrerPolicy"]["ReferrerPolicy"] == "same-origin", name
        assert security["FrameOptions"]["FrameOption"] == "SAMEORIGIN", name


def test_app_behaviors_enforce_the_stage_one_csp(compute):
    for name, behavior in _behaviors(compute).items():
        if name == I3X_EXPLORER_PATH:
            continue
        csp = _policy_config(compute, behavior)["SecurityHeadersConfig"]["ContentSecurityPolicy"]
        assert csp["Override"] is True
        assert csp["ContentSecurityPolicy"] == APP_CONTENT_SECURITY_POLICY, name


def test_the_csp_blocks_remote_images_and_framing_but_keeps_the_charts():
    directives = dict(d.split(" ", 1) for d in APP_CONTENT_SECURITY_POLICY.split("; "))
    assert directives["img-src"] == "'self' data:"          # audit 05/#1 exfil path
    assert directives["frame-ancestors"] == "'self'"
    assert directives["object-src"] == "'none'"
    # The answer charts are an inline script in a sandboxed srcdoc iframe,
    # which inherits this policy (verify-1-4-5.md): stage 1 keeps it.
    assert directives["script-src"] == "'self' 'unsafe-inline'"
    assert "'unsafe-eval'" not in APP_CONTENT_SECURITY_POLICY
    # Video briefings play from presigned S3 URLs.
    assert "https://*.amazonaws.com" in directives["media-src"]


def test_the_explorer_keeps_its_own_meta_csp(compute):
    """The explorer dials plant servers (connect-src * in its meta CSP); a
    header CSP would intersect with it and cut those calls off."""
    config = _policy_config(compute, _behaviors(compute)[I3X_EXPLORER_PATH])
    assert "ContentSecurityPolicy" not in config["SecurityHeadersConfig"]


def test_the_explorer_behavior_keeps_edge_auth(compute):
    behaviors = _behaviors(compute)
    default_edge = behaviors["default"].get("LambdaFunctionAssociations")
    assert behaviors[I3X_EXPLORER_PATH].get("LambdaFunctionAssociations") == default_edge


def test_policy_names_carry_the_region(compute):
    for policy in _of_type(compute, "AWS::CloudFront::ResponseHeadersPolicy").values():
        assert "AWS::Region" in json.dumps(policy["Properties"]["ResponseHeadersPolicyConfig"]["Name"])


def test_the_web_acl_rate_limits_the_sign_in_routes(compute):
    (acl,) = _of_type(compute, "AWS::WAFv2::WebACL").values()
    (rule,) = [r for r in acl["Properties"]["Rules"] if r["Name"] == AUTH_RATE_LIMIT_RULE_NAME]
    assert rule["Action"] == {"Block": {}}
    statement = rule["Statement"]["RateBasedStatement"]
    assert statement["AggregateKeyType"] == "IP" and 10 <= statement["Limit"] <= 1000
    match = statement["ScopeDownStatement"]["ByteMatchStatement"]
    assert match["SearchString"] == AUTH_RATE_LIMIT_PATH_PREFIX == "/api/auth/"
    assert match["PositionalConstraint"] == "STARTS_WITH"
    priorities = [r["Priority"] for r in acl["Properties"]["Rules"]]
    assert len(priorities) == len(set(priorities))


def test_the_app_edge_headers_carry_no_second_report_only_csp():
    # The ADT app's enforcing CSP comes from the response headers policy; the
    # sign-in edge function adds only the plain security headers for it. The
    # ERP dashboard and HighByte UI keep their report-only policy.
    from stacks._edge_auth import edge_http_headers
    app_headers = json.loads(edge_http_headers(allow_websockets=False, report_only_csp=False))
    assert "Content-Security-Policy-Report-Only" not in app_headers
    assert app_headers["X-Content-Type-Options"] == "nosniff"
    assert "Content-Security-Policy-Report-Only" in json.loads(
        edge_http_headers(allow_websockets=True))


def test_the_app_task_passes_the_claim_key_to_systems_it_onboards(compute):
    # The app builds a newly onboarded system's runtime env from its own env;
    # without the key ARN that system cannot verify identity claims until the
    # next deploy.
    (task_def,) = _of_type(compute, "AWS::ECS::TaskDefinition").values()
    env = {e["Name"]: e.get("Value")
           for e in task_def["Properties"]["ContainerDefinitions"][0]["Environment"]}
    assert "SYSTEM_IDENTITY_CLAIM_SECRET_ARN" in env
    assert env["SYSTEM_IDENTITY_CLAIM_SECRET_ARN"]
