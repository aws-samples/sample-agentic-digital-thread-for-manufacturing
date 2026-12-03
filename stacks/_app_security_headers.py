# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Security response headers on every behavior of the ADT app distribution.

Audit 04/#7 and 05/#5: the app distribution sent no security headers on
``/api/*``, ``/health`` and ``/js/vendor/*``, and none at all with edge auth
off (the workshop default); the only CSP was the Authorization@Edge
``HttpHeaders`` function's report-only one, on the default behavior only.

Each behavior now carries a CloudFront response headers policy: HSTS,
``X-Content-Type-Options: nosniff``, ``Referrer-Policy: same-origin``,
``X-Frame-Options: SAMEORIGIN`` and an ENFORCING Content-Security-Policy
with ``frame-ancestors 'self'``. With edge auth on, the default behavior also
keeps the HttpHeaders function; its report-only CSP stays a second header.

The CSP is stage 1 of a staged rollout (verify-1-4-5.md):

* ``img-src 'self' data:`` stops a model- or user-written markdown image from
  loading a remote URL (the exfiltration path of audit 05/#1).
* ``script-src`` keeps ``'unsafe-inline'``: an answer chart renders as an
  inline ``<script>`` inside a sandboxed ``srcdoc`` iframe, and a srcdoc
  document inherits this policy. ``index.html`` and ``admin.html`` also
  carry an inline theme script. Dropping it needs a nonce or hash on the
  chart document first (stage 2). ``'unsafe-eval'`` is gone: the bundle
  (Vite, Chart.js, cytoscape, marked, DOMPurify) calls neither eval nor
  ``new Function``.
* ``media-src`` admits ``https://*.amazonaws.com`` for the video briefings,
  which play from presigned Amazon S3 URLs; ``connect-src`` keeps the
  report-only policy's AWS and Cognito hosts.
* Fonts are vendored (``/fonts/*``) and the styles use ``data:`` SVGs.

The i3X explorer (``/i3x-explorer*``) is a separate SPA that dials the plant
servers the user names (HighByte, SiteWise i3X), so its own index.html
carries an enforcing meta CSP with ``connect-src *`` and ``script-src
'self'``. A header CSP is enforced together with the meta one, so the app's
``connect-src`` would cut the explorer off; its behavior gets the same
headers without a CSP and keeps its meta policy. A meta CSP cannot set
``frame-ancestors``, so ``X-Frame-Options`` covers framing there.

The ERP dashboard and HighByte distributions are unchanged: their default
behaviors keep the HttpHeaders function (HSTS, nosniff, X-Frame-Options,
report-only CSP). An enforcing CSP for Streamlit and the HighByte UI needs a
live check of each first.
"""
from __future__ import annotations

from aws_cdk import Duration, aws_cloudfront as cloudfront
from constructs import Construct

#: The app's enforcing Content-Security-Policy (stage 1, see the module docstring).
APP_CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self' data:",
    "media-src 'self' https://*.amazonaws.com",
    "connect-src 'self' https://*.amazonaws.com https://*.amazoncognito.com",
    "frame-src 'self'",
    "frame-ancestors 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
))

#: Path pattern of the i3X explorer SPA (agents/server.py mounts it there).
I3X_EXPLORER_PATH = "/i3x-explorer*"

#: HSTS max-age: one year, as the HttpHeaders function sends it.
HSTS_MAX_AGE = Duration.days(365)


def _security_headers(csp: str | None) -> cloudfront.ResponseSecurityHeadersBehavior:
    return cloudfront.ResponseSecurityHeadersBehavior(
        strict_transport_security=cloudfront.ResponseHeadersStrictTransportSecurity(
            access_control_max_age=HSTS_MAX_AGE, include_subdomains=True,
            preload=True, override=True),
        content_type_options=cloudfront.ResponseHeadersContentTypeOptions(override=True),
        referrer_policy=cloudfront.ResponseHeadersReferrerPolicy(
            referrer_policy=cloudfront.HeadersReferrerPolicy.SAME_ORIGIN, override=True),
        frame_options=cloudfront.ResponseHeadersFrameOptions(
            frame_option=cloudfront.HeadersFrameOption.SAMEORIGIN, override=True),
        content_security_policy=(
            cloudfront.ResponseHeadersContentSecurityPolicy(
                content_security_policy=csp, override=True) if csp else None),
    )


class AppSecurityHeaders:
    """The two response headers policies of the app distribution."""

    def __init__(self, scope: Construct, *, region: str):
        # Response headers policies are global per account: the Region keeps
        # two deployments in one account (different Regions) apart.
        self.app = cloudfront.ResponseHeadersPolicy(
            scope, "AdtAppSecurityHeaders",
            response_headers_policy_name=f"adt-app-security-headers-{region}",
            comment="ADT app: HSTS, nosniff, referrer, framing and the enforcing CSP",
            security_headers_behavior=_security_headers(APP_CONTENT_SECURITY_POLICY))
        self.explorer = cloudfront.ResponseHeadersPolicy(
            scope, "AdtExplorerSecurityHeaders",
            response_headers_policy_name=f"adt-i3x-explorer-security-headers-{region}",
            comment="ADT i3X explorer: the app headers without a CSP (its meta CSP applies)",
            security_headers_behavior=_security_headers(None))
