# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: Apache-2.0

"""Policy YAML -> SandboxPolicy conversion tests (needs the openshell SDK)."""

from __future__ import annotations

import pytest
import yaml

openshell = pytest.importorskip("openshell", reason="openshell SDK not installed")

from inspect_openshell_k8s_sandbox._policy import load_policy


QUICKSTART = """\
version: 1
filesystem_policy:
  include_workdir: true
  read_only: [/bin, /usr, /lib]
  read_write: [/sandbox, /tmp]
landlock:
  compatibility: best_effort
network_policies:
  github_api:
    name: github-api-readonly
    endpoints:
      - host: api.github.com
        port: 443
        protocol: rest
        enforcement: enforce
        access: read-only
    binaries:
      - {path: /usr/bin/curl}
"""


def _write(tmp_path, text: str):
    path = tmp_path / "policy.yaml"
    path.write_text(text)
    return path


def test_quickstart_converts(tmp_path):
    policy = load_policy(_write(tmp_path, QUICKSTART))
    assert policy.version == 1
    assert policy.filesystem.include_workdir is True
    assert list(policy.filesystem.read_write) == ["/sandbox", "/tmp"]
    assert policy.landlock.compatibility == "best_effort"
    rule = policy.network_policies["github_api"]
    endpoint = rule.endpoints[0]
    assert endpoint.host == "api.github.com"
    assert endpoint.port == 443
    # enum spellings are rewritten to the message names
    assert endpoint.enforcement == 1  # NETWORK_ENFORCEMENT_MODE_ENFORCE
    assert endpoint.access == 1  # NETWORK_ACCESS_PRESET_READ_ONLY
    assert rule.binaries[0].path == "/usr/bin/curl"


def test_filesystem_policy_key_is_renamed(tmp_path):
    policy = load_policy(_write(tmp_path, QUICKSTART))
    assert policy.filesystem.read_only == ["/bin", "/usr", "/lib"]


def test_unknown_top_level_key_is_rejected_with_path(tmp_path):
    bad = QUICKSTART + "netwrok_policies: {}\n"
    with pytest.raises(ValueError, match="netwrok_policies"):
        load_policy(_write(tmp_path, bad))


def test_unknown_nested_key_is_rejected_with_path(tmp_path):
    bad = QUICKSTART.replace("read_only:", "read_onlyy:")
    with pytest.raises(ValueError):
        load_policy(_write(tmp_path, bad))


def test_bad_enum_is_rejected_with_field_name(tmp_path):
    bad = QUICKSTART.replace("enforcement: enforce", "enforcement: shout")
    with pytest.raises(ValueError, match="enforcement"):
        load_policy(_write(tmp_path, bad))


def test_empty_file_is_an_empty_policy(tmp_path):
    policy = load_policy(_write(tmp_path, ""))
    assert policy.version == 0
