# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: Apache-2.0

"""Provider behaviour with a fake transport: lifecycle, exec, files."""

from __future__ import annotations

import asyncio
import base64

import pytest
from inspect_ai.util import ExecResult

from inspect_openshell_k8s_sandbox import (
    OpenShellK8sConfig,
    OpenShellK8sSandboxEnvironment,
)


def test_default_config():
    cfg = OpenShellK8sConfig()
    assert cfg.image == "registry.access.redhat.com/ubi9/python-312:latest"
    assert cfg.workdir == "/sandbox"
    assert cfg.max_exec_seconds == 3600
    assert cfg.hide_env == ["OPENSHELL_SANDBOX"]


def test_load_rejects_unknown_keys(tmp_path):
    path = tmp_path / "openshell-k8s.yaml"
    path.write_text("imag: registry.access.redhat.com/ubi9/python-312:latest\n")
    with pytest.raises(ValueError, match="unknown keys"):
        OpenShellK8sConfig.load(str(path))


def test_load_rejects_cli_only_keys(tmp_path):
    path = tmp_path / "openshell-k8s.yaml"
    path.write_text("create_args: ['--foo']\n")
    with pytest.raises(ValueError, match="not supported"):
        OpenShellK8sConfig.load(str(path))


def test_load_rejects_tls_without_endpoint(tmp_path):
    path = tmp_path / "openshell-k8s.yaml"
    path.write_text("tls: {ca: ca.crt, cert: tls.crt, key: tls.key}\n")
    with pytest.raises(ValueError, match="endpoint"):
        OpenShellK8sConfig.load(str(path))


def test_load_rejects_bad_resources_section(tmp_path):
    path = tmp_path / "openshell-k8s.yaml"
    path.write_text("resources: {requests: {cpu: 2}, garbage: {}}\n")
    with pytest.raises(ValueError, match="requests and limits"):
        OpenShellK8sConfig.load(str(path))


def test_load_resolves_policy_relative_to_config(tmp_path):
    (tmp_path / "policy.yaml").write_text("version: 1\n")
    path = tmp_path / "openshell-k8s.yaml"
    path.write_text("policy: policy.yaml\n")
    cfg = OpenShellK8sConfig.load(str(path))
    assert cfg.policy == str((tmp_path / "policy.yaml").resolve())


def test_sample_init_creates_and_returns_default_env(fake_transport):
    async def run():
        envs = await OpenShellK8sSandboxEnvironment.sample_init("task", None, {})
        return envs

    import inspect_openshell_k8s_sandbox._sandbox as mod

    # inject the fake transport built from a default config
    def fake_transport_factory(self):
        return fake_transport

    original = OpenShellK8sConfig.transport
    mod.OpenShellK8sConfig.transport = fake_transport_factory
    try:
        envs = asyncio.run(run())
    finally:
        mod.OpenShellK8sConfig.transport = original

    (name, image, policy), = fake_transport.created
    assert name.startswith("insp-") and len(name) == len("insp-") + 12
    assert image == "registry.access.redhat.com/ubi9/python-312:latest"
    assert list(envs) == ["default"]


def test_failed_create_deletes_half_built_sandbox(fake_transport):
    class FailingTransport(type(fake_transport)):
        async def create(self, name, image, policy):
            raise RuntimeError("admission denied")

    failing = FailingTransport()

    import inspect_openshell_k8s_sandbox._sandbox as mod

    original = OpenShellK8sConfig.transport
    mod.OpenShellK8sConfig.transport = lambda self: failing
    try:
        with pytest.raises(RuntimeError, match="admission denied"):
            asyncio.run(OpenShellK8sSandboxEnvironment.sample_init("task", None, {}))
    finally:
        mod.OpenShellK8sConfig.transport = original

    assert failing.deleted, "half-built sandbox must be deleted after a failed create"


def test_sample_cleanup_deletes_all_envs(fake_transport):
    env = OpenShellK8sSandboxEnvironment("insp-deadbeef0001", OpenShellK8sConfig(), fake_transport)
    asyncio.run(
        OpenShellK8sSandboxEnvironment.sample_cleanup("task", None, {"default": env}, interrupted=False)
    )
    assert fake_transport.deleted == ["insp-deadbeef0001"]


def test_exec_wraps_cwd_and_hide_env(fake_transport):
    env = OpenShellK8sSandboxEnvironment("sb", OpenShellK8sConfig(), fake_transport)
    asyncio.run(env.exec(["echo", "hi"], cwd="sub", timeout=5))
    call = fake_transport.exec_calls[0]
    assert call["argv"][0:2] == ["bash", "-c"]
    assert "cd /sandbox/sub" in call["argv"][2]
    assert call["argv"][2].startswith("unset OPENSHELL_SANDBOX && ")


def test_exec_rejects_user(fake_transport):
    env = OpenShellK8sSandboxEnvironment("sb", OpenShellK8sConfig(), fake_transport)
    with pytest.raises(NotImplementedError):
        asyncio.run(env.exec(["true"], user="root"))


def test_exec_rejects_oversized_stdin(fake_transport):
    fake_transport.max_stdin = 8
    env = OpenShellK8sSandboxEnvironment("sb", OpenShellK8sConfig(), fake_transport)
    with pytest.raises(ValueError, match="limited"):
        asyncio.run(env.exec(["cat"], input=b"x" * 9))


def test_write_file_chunks_large_files(fake_transport):
    env = OpenShellK8sSandboxEnvironment("sb", OpenShellK8sConfig(), fake_transport)
    payload = bytes(range(256)) * 64  # 16 KiB of binary
    asyncio.run(env.write_file("dir/out.bin", payload))
    writes = [c for c in fake_transport.exec_calls if c["stdin"]]
    assert len(writes) > 1, "a 16 KiB payload must be sent in several pieces"
    # first piece truncates, later pieces append
    assert "base64 -d >" in writes[0]["argv"][2]
    for call in writes[1:]:
        assert "base64 -d >>" in call["argv"][2]
    # pieces are valid base64 multiples of 4 and reassemble to the payload
    joined = b"".join(c["stdin"] for c in writes)
    assert base64.b64decode(joined) == payload


def test_read_file_roundtrip(fake_transport):
    payload = b"\x00\x01payload\xff"

    async def handler(name, argv, *, stdin=None, env=None, timeout=None):
        return ExecResult(success=True, returncode=0, stdout=base64.b64encode(payload).decode(), stderr="")

    fake_transport.exec = handler  # type: ignore[assignment]
    env = OpenShellK8sSandboxEnvironment("sb", OpenShellK8sConfig(), fake_transport)
    data = asyncio.run(env.read_file("f.bin", text=False))
    assert data == payload


def test_large_command_spills_to_file(fake_transport):
    env = OpenShellK8sSandboxEnvironment("sb", OpenShellK8sConfig(), fake_transport)
    big = "x" * 40000
    asyncio.run(env.exec(["python", "-c", big], timeout=10))
    calls = fake_transport.exec_calls
    # first call: the write_file chunk(s) for the spilled script
    # last call: the actual exec of the script file
    final = calls[-1]
    assert final["argv"] == ["bash", "/tmp/.cmd-" + final["argv"][1].split(".cmd-", 1)[1][:16] + ".sh"] or final["argv"][0] == "bash"
    assert final["argv"][1].startswith("/tmp/.cmd-") and final["argv"][1].endswith(".sh")
    # no argv element exceeds the gateway limit
    for call in calls:
        for arg in call["argv"]:
            assert len(arg.encode()) <= 32768, arg[:80]


def test_small_command_does_not_spill(fake_transport):
    env = OpenShellK8sSandboxEnvironment("sb", OpenShellK8sConfig(), fake_transport)
    asyncio.run(env.exec(["echo", "hi"], timeout=10))
    assert fake_transport.exec_calls[-1]["argv"][:2] == ["bash", "-c"]
