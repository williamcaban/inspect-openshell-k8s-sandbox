# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: Apache-2.0

"""ComposeConfig bridge: Harbor task -> openshell-k8s config."""

from __future__ import annotations

import pytest

pytest.importorskip("openshell", reason="openshell SDK not installed")

from inspect_ai.util._sandbox.compose import ComposeConfig, ComposeService

from inspect_openshell_k8s_sandbox._compose import from_compose, is_compose
from inspect_openshell_k8s_sandbox._sandbox import OpenShellK8sConfig


def make_compose(**service_kwargs) -> ComposeConfig:
    service = ComposeService(**service_kwargs)
    return ComposeConfig(services={"default": service})


def test_is_compose_positive():
    assert is_compose(make_compose(image="img:tag")) is True


def test_is_compose_negative_on_path_string():
    assert is_compose("/path/to/openshell-k8s.yaml") is False


def test_is_compose_negative_on_empty_services():
    class Fake:
        services = {}

    assert is_compose(Fake()) is False


def test_single_service_image_flows_through():
    cfg = from_compose(make_compose(image="quay.io/x/y:1.0", network_mode="none"))
    assert cfg.image == "quay.io/x/y:1.0"
    assert cfg.workdir == "/app"


def test_build_is_rejected_with_actionable_message():
    with pytest.raises(ValueError, match="build:"):
        from_compose(ComposeConfig(services={"default": ComposeService(build=".")}))


def test_missing_image_and_build_is_rejected():
    with pytest.raises(ValueError, match="no image and no build"):
        from_compose(ComposeConfig(services={"default": ComposeService()}))


def test_multi_service_is_rejected_with_service_names():
    compose = ComposeConfig(
        services={"web": ComposeService(image="a"), "sidecar": ComposeService(image="b")}
    )
    with pytest.raises(ValueError, match="sidecar"):
        from_compose(compose)


def test_network_none_produces_deny_all_policy():
    cfg = from_compose(make_compose(image="img", network_mode="none"))
    # policy is a SandboxPolicy message, not a path
    assert not isinstance(cfg.policy, (str,))
    assert cfg.policy.filesystem.read_write  # ruleset exists
    rw = list(cfg.policy.filesystem.read_write)
    assert "/app" in rw and "/tests" in rw and "/solution" in rw and "/logs" in rw and "/dev/null" in rw
    # no network policies => deny-all egress
    assert len(cfg.policy.network_policies) == 0


def test_network_bridge_without_policy_env_fails_closed(monkeypatch):
    monkeypatch.delenv("OPENSHELL_K8S_POLICY", raising=False)
    with pytest.raises(ValueError, match="OPENSHELL_K8S_POLICY"):
        from_compose(make_compose(image="img", network_mode="bridge"))


def test_network_bridge_with_policy_env_uses_that_file(monkeypatch, tmp_path):
    policy = tmp_path / "egress.yaml"
    policy.write_text(
        "version: 1\n"
        "filesystem_policy:\n"
        "  include_workdir: true\n"
        "  read_only: [/bin, /usr]\n"
        "  read_write: [/sandbox]\n"
        "landlock:\n"
        "  compatibility: best_effort\n"
        "network_policies:\n"
        "  pypi:\n"
        "    name: pypi\n"
        "    endpoints:\n"
        "      - host: pypi.org\n"
        "        port: 443\n"
        "        protocol: rest\n"
        "        enforcement: enforce\n"
        "        access: read-only\n"
        "    binaries:\n"
        "      - { path: /usr/bin/curl }\n"
    )
    monkeypatch.setenv("OPENSHELL_K8S_POLICY", str(policy))
    cfg = from_compose(make_compose(image="img", network_mode="bridge"))
    assert cfg.policy == policy


def test_network_bridge_policy_env_missing_file(monkeypatch):
    monkeypatch.setenv("OPENSHELL_K8S_POLICY", "/does/not/exist.yaml")
    with pytest.raises(ValueError, match="does not exist"):
        from_compose(make_compose(image="img", network_mode="bridge"))


def test_unknown_network_mode_rejected():
    with pytest.raises(ValueError, match="network_mode"):
        from_compose(make_compose(image="img", network_mode="isolated"))


def test_resources_from_cpus_and_mem_limit():
    cfg = from_compose(make_compose(image="img", cpus=1, mem_limit="2048m", network_mode="none"))
    assert cfg.resources == {
        "requests": {"cpu": "1", "memory": "2048Mi"},
        "limits": {"cpu": "1", "memory": "2048Mi"},
    }


def test_no_resources_when_unset():
    cfg = from_compose(make_compose(image="img", network_mode="none"))
    assert cfg.resources is None


def test_environment_dict_passthrough():
    cfg = from_compose(make_compose(image="img", network_mode="none", environment={"A": "1", "B": "two"}))
    assert cfg.environment == {"A": "1", "B": "two"}


def test_environment_list_passthrough():
    cfg = from_compose(make_compose(image="img", network_mode="none", environment=["A=1", "B=two"]))
    assert cfg.environment == {"A": "1", "B": "two"}


def test_compose_override_still_uses_yaml(tmp_path):
    # A plain YAML path keeps the non-Harbor flow intact.
    cfg = OpenShellK8sConfig.load(None)
    assert cfg.image == "registry.access.redhat.com/ubi9/python-312:latest"
