# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: Apache-2.0

"""SdkTransport behaviour with a fake SDK client (no gateway)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import inspect_openshell_k8s_sandbox._transport as transport_mod
from inspect_openshell_k8s_sandbox._transport import SdkTransport, _struct_from

openshell = pytest.importorskip("openshell", reason="openshell SDK not installed")

from openshell._proto import openshell_pb2  # noqa: E402


class FakeClient:
    def __init__(self):
        self.created_specs = []
        self.created_labels = []
        self.exec_calls = []
        self.delete_calls = []
        self.wait_deleted_calls = []
        self.exec_result = SimpleNamespace(exit_code=0, stdout="ok", stderr="")
        self.create_error: Exception | None = None
        self._closed = False

    def health(self):
        return SimpleNamespace(version="0.1.12")

    def create(self, *, workspace, name, spec=None, labels=None, **kwargs):
        if self.create_error:
            raise self.create_error
        self.created_specs.append(spec)
        self.created_labels.append(labels)
        return SimpleNamespace(id="sandbox-id-123")

    def wait_ready(self, name, *, workspace, timeout_seconds):
        return SimpleNamespace(id="sandbox-id-123")

    def exec(self, name, command, *, workspace, env=None, stdin=None, timeout_seconds=None, no_login_shell=False):
        self.exec_calls.append(
            {
                "name": name,
                "command": command,
                "workspace": workspace,
                "env": env,
                "stdin": stdin,
                "timeout_seconds": timeout_seconds,
                "no_login_shell": no_login_shell,
            }
        )
        return self.exec_result

    def delete(self, name, *, workspace, allow_missing=False):
        self.delete_calls.append((name, allow_missing))
        return SimpleNamespace(sandbox_id="sandbox-id-123")

    def wait_deleted(self, name, *, workspace, timeout_seconds, expected_sandbox_id):
        self.wait_deleted_calls.append((name, expected_sandbox_id))

    def close(self):
        self._closed = True


@pytest.fixture
def fake_client(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(transport_mod, "_clients", {})
    monkeypatch.setattr(SdkTransport, "_client", lambda self: client)
    return client


def test_struct_from_stringifies_quantities():
    struct = _struct_from({"requests": {"cpu": 2, "memory": "3Gi"}, "limits": {"cpu": "2"}})
    assert struct.fields["requests"].struct_value.fields["cpu"].string_value == "2"
    assert struct.fields["requests"].struct_value.fields["memory"].string_value == "3Gi"
    assert struct.fields["limits"].struct_value.fields["cpu"].string_value == "2"


def test_create_builds_template_with_k8s_keys(fake_client):
    t = SdkTransport(
        runtime_class="kata",
        resources={"requests": {"cpu": 2, "memory": "3Gi"}, "limits": {"cpu": 2, "memory": "3Gi"}},
        environment={"HF_HUB_OFFLINE": "1"},
        workspace="team-a",
    )
    asyncio.run(t.create("insp-abc123", "registry.access.redhat.com/ubi9/python-312:latest", None))
    spec = fake_client.created_specs[0]
    assert spec.template.image == "registry.access.redhat.com/ubi9/python-312:latest"
    assert spec.template.runtime_class_name == "kata"
    assert spec.template.resources.fields["requests"].struct_value.fields["cpu"].string_value == "2"
    assert dict(spec.environment) == {"HF_HUB_OFFLINE": "1"}
    # managed label lets ops find and clean up leaked sandboxes
    assert fake_client.created_labels[0] == {"inspect-openshell-k8s-sandbox": "1"}


def test_create_without_k8s_keys_leaves_them_unset(fake_client):
    t = SdkTransport()
    asyncio.run(t.create("insp-abc123", "registry.access.redhat.com/ubi9/python-312:latest", None))
    spec = fake_client.created_specs[0]
    assert spec.template.runtime_class_name == ""
    assert not spec.template.HasField("resources") or len(spec.template.resources.fields) == 0


def test_create_maps_runtime_class_admission_error(fake_client):
    fake_client.create_error = RuntimeError(
        "RuntimeClass 'kata': external resource not admitted by required labels"
    )
    t = SdkTransport(runtime_class="kata")
    with pytest.raises(RuntimeError, match="kubectl label runtimeclass kata"):
        asyncio.run(t.create("insp-abc123", "registry.access.redhat.com/ubi9/python-312:latest", None))


def test_exec_uses_max_exec_seconds_when_no_timeout(fake_client):
    t = SdkTransport(max_exec_seconds=120)
    asyncio.run(t.exec("sb", ["bash", "-c", "true"], stdin=None, env={"A": "b"}, timeout=None))
    call = fake_client.exec_calls[0]
    assert call["timeout_seconds"] == 120
    assert call["no_login_shell"] is True
    assert call["env"] == {"A": "b"}


def test_exec_exit_124_after_limit_is_a_timeout(fake_client):
    class SlowClient(FakeClient):
        def exec(self, *a, **kwargs):
            self.exec_calls.append(kwargs)
            import time

            time.sleep(0.05)
            return SimpleNamespace(exit_code=124, stdout="", stderr="")

    client = SlowClient()
    import inspect_openshell_k8s_sandbox._transport as m

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(m.SdkTransport, "_client", lambda self: client)
        t = m.SdkTransport(max_exec_seconds=1)
        with pytest.raises(TimeoutError):
            asyncio.run(t.exec("sb", ["sleep", "100"], stdin=None, env=None, timeout=0))


def test_exec_exit_124_early_is_a_real_result(fake_client):
    fake_client.exec_result = SimpleNamespace(exit_code=124, stdout="", stderr="")
    t = SdkTransport(max_exec_seconds=3600)
    result = asyncio.run(t.exec("sb", ["bash", "-c", "exit 124"], stdin=None, env=None, timeout=None))
    assert result.returncode == 124
    assert result.success is False


def test_delete_waits_for_the_sandbox_to_be_gone(fake_client):
    t = SdkTransport()
    asyncio.run(t.delete("insp-abc123"))
    assert fake_client.delete_calls == [("insp-abc123", True)]
    assert fake_client.wait_deleted_calls == [("insp-abc123", "sandbox-id-123")]


def test_env_var_endpoint_and_tls_override(monkeypatch, tmp_path):
    import inspect_openshell_k8s_sandbox._transport as transport_mod

    captured = {}

    class FakeTlsConfig:
        def __init__(self, ca_path, cert_path, key_path):
            captured["tls"] = (str(ca_path), str(cert_path), str(key_path))

    class FakeClient:
        def __init__(self, endpoint, tls=None, timeout=None):
            captured["endpoint"] = endpoint
            captured["tls_obj"] = tls
            captured["timeout"] = timeout

        def close(self):
            pass

    import openshell as sdk

    monkeypatch.setattr(sdk, "SandboxClient", FakeClient)
    monkeypatch.setattr(sdk, "TlsConfig", FakeTlsConfig)
    monkeypatch.setattr(transport_mod, "_clients", {})

    ca = tmp_path / "ca.crt"; ca.write_text("x")
    cert = tmp_path / "tls.crt"; cert.write_text("x")
    key = tmp_path / "tls.key"; key.write_text("x")
    monkeypatch.setenv("OPENSHELL_K8S_ENDPOINT", "gateway.example.svc:8080")
    monkeypatch.setenv("OPENSHELL_K8S_TLS_CA", str(ca))
    monkeypatch.setenv("OPENSHELL_K8S_TLS_CERT", str(cert))
    monkeypatch.setenv("OPENSHELL_K8S_TLS_KEY", str(key))

    transport = transport_mod.SdkTransport()
    transport._client()
    assert captured["endpoint"] == "gateway.example.svc:8080"
    assert captured["tls"] == (str(ca), str(cert), str(key))


def test_env_var_endpoint_requires_all_tls_files(monkeypatch):
    import inspect_openshell_k8s_sandbox._transport as transport_mod

    monkeypatch.setattr(transport_mod, "_clients", {})
    monkeypatch.setenv("OPENSHELL_K8S_ENDPOINT", "gateway.example.svc:8080")
    monkeypatch.setenv("OPENSHELL_K8S_TLS_CA", "/tmp/only-ca.crt")
    monkeypatch.delenv("OPENSHELL_K8S_TLS_CERT", raising=False)
    monkeypatch.delenv("OPENSHELL_K8S_TLS_KEY", raising=False)

    transport = transport_mod.SdkTransport()
    with pytest.raises(ValueError, match="TLS"):
        transport._client()
