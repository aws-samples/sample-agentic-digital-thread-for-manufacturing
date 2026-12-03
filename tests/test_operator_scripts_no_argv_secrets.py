# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Operator scripts keep secrets off argv and the bearer off stdout (audit 05/#7).

* scripts/mint-query-token.sh sends the client secret to curl on stdin and
  prints the minted bearer only with an explicit --header or --json; with no
  output flag it exits 2 before any AWS call.
* scripts/onboarding_smoketest.sh hands the demo password to the harness in
  its ADT_PASSWORD env fallback, never as --password on argv.
"""
from __future__ import annotations

import os
import re
import subprocess  # nosec B404 - fixed internal argv list only
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MINT = REPO_ROOT / "scripts" / "mint-query-token.sh"
SMOKE = REPO_ROOT / "scripts" / "onboarding_smoketest.sh"


def test_mint_without_an_output_flag_prints_no_bearer_and_calls_nothing(tmp_path):
    # An `aws` on PATH that records any call: none may happen.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "called"
    for name in ("aws", "curl"):
        tool = fake_bin / name
        tool.write_text(f"#!/bin/sh\ntouch {marker}\n")
        tool.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(["bash", str(MINT)], env=env,  # nosec B603 - fixed argv
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "--header" in result.stderr
    assert not marker.exists()


def test_mint_sends_the_client_secret_on_stdin():
    text = MINT.read_text()
    assert "client_secret@-" in text
    assert not re.search(r"client_secret=\$", text)


def test_smoketest_keeps_the_password_off_argv():
    text = SMOKE.read_text()
    args_lines = [line for line in text.splitlines() if line.lstrip().startswith("ARGS=(")]
    assert args_lines and all("--password" not in line for line in args_lines)
    assert 'export ADT_PASSWORD="$PASSWORD"' in text
