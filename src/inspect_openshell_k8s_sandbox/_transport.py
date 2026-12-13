# Copyright (c) 2026 Retnan Daser
# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: MIT

"""How the provider talks to an OpenShell gateway.

This package targets the Kubernetes compute driver of OpenShell (tested on
OpenShift 4.22 with the OpenShell 0.1.9 gateway). It talks to the gateway with
the OpenShell Python SDK over gRPC, so the eval host needs no ``openshell``
binary and no ``docker``: sandboxes are pods created by the gateway, chosen by
the gateway's driver configuration.

Connection options, in order of precedence in the config file:

* ``endpoint`` (+ ``tls`` with ``ca``, ``cert``, ``key``): connect directly to a
  gateway, for example from inside a pod where no gateway was registered.
* ``gateway``: the name of a gateway registered with ``openshell gateway add``;
  the active gateway is used when unset. Credentials come from
  ``~/.config/openshell/gateways/<name>`` (mTLS bundle or OIDC as registered).

Kubernetes-specific options (``runtime_class``, ``resources``) are sent as the
sandbox template's ``runtime_class_name`` and ``resources`` fields, so the
gateway and the Kubernetes driver, not this package, enforce them. A
RuntimeClass the gateway does not admit is reported back with the label the
cluster operator must set on the RuntimeClass.
"""

from __future__ import annotations

import asyncio
import os
import atexit
import logging
import math
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from inspect_ai.util import ExecResult

CLI = "openshell"
log = logging.getLogger(__name__)

# The SDK sends stdin inside one gRPC message, and the gateway accepts at most
# 1 MiB per message (measured: 2 MB fails with "decoded message length too
# large ... limit is: 1048576 bytes"). Leave room for the command and env.
SDK_STDIN_LIMIT = 1024 * 1024 - 64 * 1024
DEFAULT_WORKSPACE = "default"
# Label applied to every sandbox this provider creates, so leaked sandboxes
# from interrupted runs can be found and deleted with the OpenShell CLI.
MANAGED_LABEL = "inspect-openshell-k8s-sandbox"
MANAGED_LABEL_VALUE = "1"
RUNTIME_CLASS_LABEL_HINT = "openshell.ai/sandbox-attachable=true"


def _struct_from(mapping: Mapping[str, Any]) -> Any:
    """Convert a (possibly nested) mapping to a protobuf Struct.

    Scalar leaves are stringified: Kubernetes quantities (``2``, ``3Gi``) are
    accepted by the driver when sent as strings.
    """
    from google.protobuf import json_format, struct_pb2

    def stringify(node: Any) -> Any:
        if isinstance(node, dict):
            return {str(k): stringify(v) for k, v in node.items()}
        if isinstance(node, (list, tuple)):
            return [stringify(v) for v in node]
        if node is None or isinstance(node, (str, bool)):
            return node
        return str(node)

    return json_format.ParseDict(stringify(dict(mapping)), struct_pb2.Struct())


_clients: dict[tuple[Any, ...], Any] = {}
_clients_lock = threading.Lock()


def _sdk_client(key: tuple[Any, ...], build: Any) -> Any:
    """One gRPC client per gateway for the whole process (channels are thread-safe)."""
    with _clients_lock:
        client = _clients.get(key)
        if client is None:
            client = build()
            _clients[key] = client
            atexit.register(client.close)
        return client


def _sandbox_policy(policy: Any) -> Any:
    """Resolve a policy argument: a YAML path, or a prebuilt SandboxPolicy message."""
    from ._policy import load_policy

    if isinstance(policy, (str, Path)):
        return load_policy(policy)
    return policy


def _wrap_create_error(exc: Exception, runtime_class: str | None) -> RuntimeError:
    message = str(exc)
    if runtime_class and "not admitted" in message:
        return RuntimeError(
            f"openshell sandbox create failed: the gateway did not admit RuntimeClass {runtime_class!r}. "
            f"The cluster must label it first, for example:\n"
            f"  kubectl label runtimeclass {runtime_class} {RUNTIME_CLASS_LABEL_HINT}\n"
            f"(the label above is the default; on OpenShift use `oc` and check the gateway's "
            f"`resource_admission.required_labels` setting)\n"
            f"gateway said: {message}"
        )
    return RuntimeError(f"openshell sandbox create failed: {message}")


@dataclass
class SdkTransport:
    gateway: str | None = None
    workspace: str | None = None
    endpoint: str | None = None
    tls_ca: str | None = None
    tls_cert: str | None = None
    tls_key: str | None = None
    max_exec_seconds: int = 3600
    runtime_class: str | None = None
    resources: Mapping[str, Any] | None = None
    environment: Mapping[str, str] | None = None
    name: str = "sdk"
    max_stdin: int = SDK_STDIN_LIMIT

    @property
    def _workspace(self) -> str:
        return self.workspace or DEFAULT_WORKSPACE

    def _client(self) -> Any:
        try:
            from openshell import SandboxClient, TlsConfig
        except ImportError as exc:  # pragma: no cover - only without the SDK installed
            raise RuntimeError(
                "inspect-openshell-k8s-sandbox needs the OpenShell Python SDK: "
                "`pip install openshell` (0.1.9+, Python 3.11+)."
            ) from exc

        # Env-var override for direct connections, e.g. in-cluster runs where no
        # gateway was registered: OPENSHELL_K8S_ENDPOINT (host:port) plus the mTLS
        # files OPENSHELL_K8S_TLS_CA, OPENSHELL_K8S_TLS_CERT, OPENSHELL_K8S_TLS_KEY
        # (the CA may contain the public root for passthrough Routes; see README).
        endpoint = self.endpoint or os.environ.get("OPENSHELL_K8S_ENDPOINT")
        env_ca, env_cert, env_key = (os.environ.get(k) for k in (
            "OPENSHELL_K8S_TLS_CA", "OPENSHELL_K8S_TLS_CERT", "OPENSHELL_K8S_TLS_KEY"))
        if endpoint and not self.endpoint and any((env_ca, env_cert, env_key)):
            if not all((env_ca, env_cert, env_key)):
                raise ValueError(
                    "OPENSHELL_K8S_ENDPOINT with TLS needs all of OPENSHELL_K8S_TLS_CA, "
                    "OPENSHELL_K8S_TLS_CERT, OPENSHELL_K8S_TLS_KEY"
                )
            tls_ca, tls_cert, tls_key = env_ca, env_cert, env_key
        else:
            tls_ca, tls_cert, tls_key = self.tls_ca, self.tls_cert, self.tls_key

        key = (endpoint, self.gateway, tls_ca, tls_cert, tls_key)

        def build() -> Any:
            if endpoint:
                tls = None
                if tls_ca or tls_cert or tls_key:
                    if not (tls_ca and tls_cert and tls_key):
                        raise ValueError("tls needs ca, cert and key together")
                    tls = TlsConfig(ca_path=Path(tls_ca), cert_path=Path(tls_cert), key_path=Path(tls_key))
                return SandboxClient(endpoint, tls=tls, timeout=120)
            return SandboxClient.from_active_cluster(cluster=self.gateway, timeout=120)

        return _sdk_client(key, build)

    async def task_init(self) -> None:
        from importlib.metadata import version

        client = await asyncio.to_thread(self._client)
        health = await asyncio.to_thread(client.health)
        sdk_version = version("openshell")
        if health.version != sdk_version:
            log.warning(
                "OpenShell gateway is %s but the openshell SDK is %s; OpenShell recommends matching "
                "them, and a mismatch may fail later than the CLI would.",
                health.version,
                sdk_version,
            )

    def _spec(self, image: str, policy: str | None) -> Any:
        from openshell._proto import openshell_pb2

        template = openshell_pb2.SandboxTemplate(image=image)
        if self.runtime_class:
            template.runtime_class_name = self.runtime_class
        if self.resources:
            template.resources.CopyFrom(_struct_from(self.resources))
        spec = openshell_pb2.SandboxSpec(template=template)
        if self.environment:
            spec.environment.update({str(k): str(v) for k, v in self.environment.items()})
        if policy is not None:
            spec.policy.CopyFrom(_sandbox_policy(policy))
        return spec

    async def create(self, name: str, image: str, policy: str | None) -> None:
        client = await asyncio.to_thread(self._client)
        spec = self._spec(image, policy)
        try:
            await asyncio.to_thread(
                client.create,
                workspace=self._workspace,
                name=name,
                spec=spec,
                labels={MANAGED_LABEL: MANAGED_LABEL_VALUE},
            )
        except Exception as exc:
            raise _wrap_create_error(exc, self.runtime_class) from exc
        await asyncio.to_thread(client.wait_ready, name, workspace=self._workspace, timeout_seconds=600)

    async def exec(
        self,
        name: str,
        argv: list[str],
        *,
        stdin: bytes | None,
        env: dict[str, str] | None,
        timeout: float | None,
    ) -> ExecResult[str]:
        client = await asyncio.to_thread(self._client)
        seconds = math.ceil(timeout) if timeout else self.max_exec_seconds
        started = time.monotonic()
        result = await asyncio.to_thread(
            client.exec,
            name,
            argv,
            workspace=self._workspace,
            env=env,
            stdin=stdin,
            timeout_seconds=seconds,
            no_login_shell=True,
        )
        # The gateway enforces the timeout and reports it as exit code 124. A command
        # that itself exits 124 sooner is a real result, not a timeout.
        if result.exit_code == 124 and time.monotonic() - started >= seconds - 1:
            raise TimeoutError(f"timed out after {seconds}s in sandbox exec")
        return ExecResult(
            success=result.exit_code == 0,
            returncode=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
        )

    async def delete(self, name: str) -> None:
        client = await asyncio.to_thread(self._client)
        deleted = await asyncio.to_thread(
            client.delete, name, workspace=self._workspace, allow_missing=True
        )
        # Wait, so that nothing is left behind once the eval returns.
        if deleted.sandbox_id:
            await asyncio.to_thread(
                client.wait_deleted,
                name,
                workspace=self._workspace,
                timeout_seconds=300,
                expected_sandbox_id=deleted.sandbox_id,
            )

    def shell_command(self, name: str) -> str:
        gateway = f"--gateway {self.gateway} " if self.gateway else ""
        workspace = f"--workspace {self.workspace} " if self.workspace else ""
        return f"{CLI} sandbox exec -n {name} {gateway}{workspace}--tty -- /bin/bash"
