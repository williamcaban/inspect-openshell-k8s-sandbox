# Copyright (c) 2026 Retnan Daser
# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: MIT

"""Inspect sandbox provider for OpenShell's Kubernetes compute driver.

One sandbox per Inspect sample, created through an OpenShell gateway over gRPC
(for example an OpenShift cluster with the OpenShell Helm chart). Kernel-level
policy (Landlock filesystem policy, network policy, seccomp) applies to
everything the agent does, including the scorer's reads. No OpenShell CLI,
Docker or cluster credentials are needed on the eval host; the gateway owns the
namespace and the sandbox pods.

Also accepts Inspect's compose sandboxes (ComposeConfig) — e.g. tasks from
inspect-harbor — and bridges them to the same sandbox specification; see the
README section "Harbor tasks".

Config (``openshell-k8s.yaml`` beside the task file, all keys optional):

    image: registry.access.redhat.com/ubi9/python-312:latest   # OCI image the gateway creates the sandbox from.
                              # Must be pullable by the cluster's nodes (mirror it
                              # to the cluster registry if it is not).
    workdir: /sandbox         # where sample files land and where exec runs.
                              # Must be writable by the sandbox user; /sandbox is.
    policy: policy.yaml       # OpenShell policy YAML; converted to the gateway's
                              # SandboxPolicy message (see _policy.py). Optional;
                              # without it the image's baked-in policy applies.
    gateway: null             # name of a registered gateway; default is the active one
    workspace: default        # OpenShell workspace (named workspaces only)
    endpoint: null            # gRPC host:port of a gateway, for example from inside
                              # a pod. Use instead of a registered gateway.
    tls:                      # with `endpoint`: mTLS files (relative to this file)
      ca: ca.crt
      cert: tls.crt
      key: tls.key
    max_exec_seconds: 3600    # ceiling for a command that has no timeout of its own
    runtime_class: kata       # Kubernetes RuntimeClass for the sandbox pod. The
                              # cluster operator must admit it: label the RuntimeClass
                              # openshell.ai/sandbox-attachable=true (or the gateway's
                              # resource_admission.required_labels). Omitted = cluster default.
    resources:                # Kubernetes requests/limits for the sandbox container.
      requests: {cpu: 2, memory: 3Gi}
      limits:   {cpu: 2, memory: 3Gi}
    environment:              # extra env vars for the sandbox runtime
      HF_HUB_OFFLINE: "1"
    hide_env: [OPENSHELL_SANDBOX]  # unset these in the agent's shell; [] to keep

Verified against OpenShell 0.1.9 (gateway, Kubernetes driver, OpenShift 4.22).
"""

from __future__ import annotations

import asyncio
import base64
import os
import shlex
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Union, overload

import yaml
from inspect_ai.util import (
    ExecResult,
    SandboxConnection,
    SandboxEnvironment,
    sandboxenv,
)

from ._compose import from_compose, is_compose
from ._transport import SdkTransport

__all__ = ["OpenShellK8sConfig", "OpenShellK8sSandboxEnvironment"]

# The gateway rejects argv elements longer than this (verified:
# INVALID_ARGUMENT "command argument 2 exceeds 32768 byte limit"). APPS-style
# tasks embed their test cases in the program, so the wrapped `bash -c` script
# can reach 100 KB; spill those to a file instead.
_ARGV_LIMIT = 32768
_SPILL_THRESHOLD = _ARGV_LIMIT - 512


def _validate_policy(policy):
    """Eagerly validate a policy path; trust prebuilt messages."""
    if isinstance(policy, (str, os.PathLike)):
        policy_path = Path(policy)
        if not policy_path.exists():
            raise FileNotFoundError(f"policy file not found: {policy}")
        from ._policy import load_policy

        load_policy(policy_path)
        return
    # SandboxPolicy message (or anything the transport accepts): force a
    # validation pass through the converter would need a path; for messages we
    # trust the producer (from_compose builds them via policy_message).
    return None


def _resolve_config(config):
    """Config may be a path (YAML) or an Inspect ComposeConfig (Harbor)."""
    if config is None or isinstance(config, (str, os.PathLike)):
        return OpenShellK8sConfig.load(config)
    if is_compose(config):
        return from_compose(config)
    raise ValueError(
        f"unsupported sandbox config {type(config).__name__!r}: "
        "expected a path to openshell-k8s.yaml or an Inspect ComposeConfig "
        "(as produced by inspect-harbor)"
    )


_CONFIG_KEYS = {
    "image",
    "workdir",
    "policy",
    "gateway",
    "workspace",
    "endpoint",
    "tls",
    "max_exec_seconds",
    "runtime_class",
    "resources",
    "environment",
    "hide_env",
}
_CLI_ONLY_KEYS = {"create_args", "exec_args"}


@dataclass
class OpenShellK8sConfig:
    image: str = "registry.access.redhat.com/ubi9/python-312:latest"
    workdir: str = "/sandbox"
    policy: object | None = None  # path (str/Path) or SandboxPolicy message
    gateway: str | None = None
    workspace: str | None = None
    endpoint: str | None = None
    tls: dict[str, str] | None = None
    max_exec_seconds: int = 3600
    runtime_class: str | None = None
    resources: dict | None = None
    environment: dict[str, str] | None = None
    hide_env: list[str] = field(default_factory=lambda: ["OPENSHELL_SANDBOX"])

    @classmethod
    def load(cls, config: str | None) -> "OpenShellK8sConfig":
        if config is None:
            return cls()
        path = Path(config)
        data = yaml.safe_load(path.read_text()) or {}
        if not isinstance(data, dict):
            raise ValueError(f"{config} must contain a mapping at the top level")
        unknown = sorted(set(data) - _CONFIG_KEYS - _CLI_ONLY_KEYS)
        if unknown:
            raise ValueError(
                f"{config}: unknown keys {unknown}. Known keys: {sorted(_CONFIG_KEYS)}."
            )
        cli_only = sorted(set(data) & _CLI_ONLY_KEYS)
        if cli_only:
            raise ValueError(
                f"{config}: {cli_only} are CLI flags and are not supported; "
                "this provider always talks to the gateway over gRPC."
            )
        if data.get("policy") and not os.path.isabs(data["policy"]):
            data["policy"] = str((path.parent / data["policy"]).resolve())
        if data.get("tls"):
            if not data.get("endpoint"):
                raise ValueError(f"{config}: `tls` needs `endpoint` (it is only used with a direct gRPC connection)")
            if set(data["tls"]) != {"ca", "cert", "key"}:
                raise ValueError(f"{config}: `tls` needs exactly ca, cert and key")
            data["tls"] = {
                k: v if os.path.isabs(v) else str((path.parent / v).resolve()) for k, v in data["tls"].items()
            }
        cfg = cls(**data)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if not isinstance(self.max_exec_seconds, int) or self.max_exec_seconds <= 0:
            raise ValueError(f"max_exec_seconds must be a positive integer, got {self.max_exec_seconds!r}")
        if self.resources is not None:
            if not isinstance(self.resources, dict):
                raise ValueError("resources must be a mapping like {requests: {...}, limits: {...}}")
            for section, value in self.resources.items():
                if section not in ("requests", "limits"):
                    raise ValueError(f"resources: only requests and limits are supported, got {section!r}")
                if not isinstance(value, dict):
                    raise ValueError(f"resources.{section} must be a mapping of resource name to quantity")
        if self.environment is not None and not isinstance(self.environment, dict):
            raise ValueError("environment must be a mapping of name to value")

    def transport(self) -> SdkTransport:
        tls = self.tls or {}
        return SdkTransport(
            gateway=self.gateway,
            workspace=self.workspace,
            endpoint=self.endpoint,
            tls_ca=tls.get("ca"),
            tls_cert=tls.get("cert"),
            tls_key=tls.get("key"),
            max_exec_seconds=self.max_exec_seconds,
            runtime_class=self.runtime_class,
            resources=self.resources,
            environment=self.environment,
        )


@sandboxenv(name="openshell-k8s")
class OpenShellK8sSandboxEnvironment(SandboxEnvironment):
    """One OpenShell sandbox (pod) per sample."""

    def __init__(self, name: str, config: OpenShellK8sConfig, transport: SdkTransport | None = None) -> None:
        super().__init__()
        self.name = name
        self.config = config
        self.transport = transport or config.transport()

    # ---- lifecycle -------------------------------------------------------

    @classmethod
    def config_files(cls) -> list[str]:
        return ["openshell-k8s.yaml", "openshell-k8s.yml"]

    @classmethod
    def default_concurrency(cls) -> int | None:
        return 4  # sandbox creation schedules a pod; tune per cluster

    @classmethod
    def config_deserialize(cls, config: dict) -> "ComposeConfig":  # noqa: F821
        """Deserialize a ComposeConfig dict (Harbor samples) from logs."""
        from inspect_ai.util._sandbox.compose import ComposeConfig

        return ComposeConfig.model_validate(config)

    @classmethod
    async def task_init(cls, task_name: str, config: str | None) -> None:
        cfg = _resolve_config(config)
        await cfg.transport().task_init()
        if cfg.policy:
            _validate_policy(cfg.policy)  # fail now, not on the first sample

    @classmethod
    async def sample_init(
        cls, task_name: str, config: str | None, metadata: dict[str, str]
    ) -> dict[str, SandboxEnvironment]:
        cfg = _resolve_config(config)
        transport = cfg.transport()
        # The gateway caps sandbox names; "insp-" + 12 hex stays well under it.
        name = f"insp-{uuid.uuid4().hex[:12]}"
        try:
            await transport.create(name, cfg.image, cfg.policy)
        except BaseException:
            # A create that failed or timed out can leave a half-built sandbox behind.
            await cls._delete_quietly(transport, name)
            raise
        env = cls(name, cfg, transport)
        made = await env._exec_raw(["mkdir", "-p", cfg.workdir], timeout=60)
        if not made.success:
            await cls._delete_quietly(transport, name)
            raise RuntimeError(
                f"cannot create workdir {cfg.workdir!r} in the sandbox (runs as the cluster's "
                f"assigned UID; /sandbox is writable): {made.stderr.strip()}"
            )
        return {"default": env}

    @staticmethod
    async def _delete_quietly(transport: SdkTransport, name: str) -> None:
        try:
            await asyncio.shield(transport.delete(name))
        except Exception:
            pass

    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: str | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        for env in environments.values():
            if isinstance(env, OpenShellK8sSandboxEnvironment):
                await env.transport.delete(env.name)

    @classmethod
    async def task_cleanup(cls, task_name: str, config: str | None, cleanup: bool) -> None:
        return None

    # ---- exec ------------------------------------------------------------

    def _resolve(self, path: str) -> str:
        return path if os.path.isabs(path) else os.path.join(self.config.workdir, path)

    async def _exec_raw(
        self,
        cmd: list[str],
        *,
        input: bytes | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> ExecResult[str]:
        return await self.transport.exec(self.name, cmd, stdin=input, env=env, timeout=timeout)

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        if user is not None:
            raise NotImplementedError("openshell-k8s sandbox: per-command `user` is not supported")
        workdir = self._resolve(cwd) if cwd else self.config.workdir
        # Run inside a shell so cwd applies and hide_env applies to the agent's
        # process only. OPENSHELL_* variables cannot be overridden via the
        # request environment (reserved prefix).
        unset = f"unset {' '.join(shlex.quote(v) for v in self.config.hide_env)} && " if self.config.hide_env else ""
        script = f"{unset}cd {shlex.quote(workdir)} && {shlex.join(cmd)}"
        data = input.encode() if isinstance(input, str) else input
        limit = self.transport.max_stdin
        if data is not None and len(data) > limit:
            raise ValueError(f"openshell-k8s sandbox: piped stdin is limited to {limit} bytes")
        if len(script.encode()) > _SPILL_THRESHOLD:
            # The gateway caps argv elements at 32 KB; spill to a file.
            path = f"/tmp/.cmd-{uuid.uuid4().hex[:16]}.sh"
            await self.write_file(path, script)
            return await self._exec_raw(["bash", path], input=data, env=env, timeout=timeout)
        return await self._exec_raw(["bash", "-c", script], input=data, env=env, timeout=timeout)

    # ---- files -----------------------------------------------------------

    async def write_file(self, file: str, contents: str | bytes) -> None:
        path = self._resolve(file)
        data = contents.encode() if isinstance(contents, str) else contents
        # base64 over stdin keeps binary safe and avoids any upload path semantics. A file is
        # sent in pieces that each fit one exec: the first truncates, the rest append. A piece
        # is a multiple of four base64 characters so it decodes on its own.
        encoded = base64.b64encode(data)
        step = max(4, self.transport.max_stdin // 4 * 4)
        pieces = [encoded[i : i + step] for i in range(0, len(encoded), step)] or [b""]
        quoted = shlex.quote(path)
        for index, piece in enumerate(pieces):
            redirect = ">" if index == 0 else ">>"
            prefix = f"mkdir -p {shlex.quote(os.path.dirname(path) or '/')} && " if index == 0 else ""
            script = f"{prefix}base64 -d {redirect} {quoted}"
            result = await self._exec_raw(["bash", "-c", script], input=piece, timeout=120)
            if not result.success:
                if "Permission denied" in result.stderr:
                    raise PermissionError(f"{file}: {result.stderr.strip()}")
                if "Is a directory" in result.stderr:
                    raise IsADirectoryError(file)
                raise RuntimeError(f"write_file {file} failed: {result.stderr.strip()}")

    @overload
    async def read_file(self, file: str, text: Literal[True] = True) -> str: ...
    @overload
    async def read_file(self, file: str, text: Literal[False]) -> bytes: ...

    async def read_file(self, file: str, text: bool = True) -> Union[str, bytes]:
        path = self._resolve(file)
        result = await self._exec_raw(["bash", "-c", f"base64 < {shlex.quote(path)}"], timeout=120)
        if not result.success:
            err = result.stderr
            if "No such file" in err:
                raise FileNotFoundError(file)
            if "Is a directory" in err:
                raise IsADirectoryError(file)
            if "Permission denied" in err:
                raise PermissionError(file)
            raise RuntimeError(f"read_file {file} failed: {err.strip()}")
        data = base64.b64decode(result.stdout)
        if text:
            return data.decode("utf-8")
        return data

    # ---- interactive -----------------------------------------------------

    async def connection(self, *, user: str | None = None) -> SandboxConnection:
        return SandboxConnection(
            type="openshell-k8s",
            command=self.transport.shell_command(self.name),
        )
