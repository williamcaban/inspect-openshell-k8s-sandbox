# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: Apache-2.0

"""Bridge from Inspect's compose sandboxes (ComposeConfig) to this provider.

inspect-harbor delivers every Harbor sample with a ComposeConfig as the
sandbox configuration (built from the task's environment/Dockerfile or
docker-compose.yaml). This module converts the single-service, prebuilt-image
case into an OpenShell sandbox specification:

* the image must be prebuilt and pullable (no Docker/Podman in this world, so
  ``build:`` is rejected);
* ``environment`` is passed through as the spec environment;
* ``network_mode: none`` maps to a deny-all-egress policy (no NetworkPolicies
  key at all, which is what produces a silent drop of all outbound on this
  gateway);
* ``network_mode: bridge``/``host`` cannot be mapped faithfully: OpenShell
  has no "open internet" switch. Set ``OPENSHELL_K8S_POLICY`` to a policy
  YAML with the egress allowlist the task needs (e.g. pypi for the verifier),
  or the task fails closed at sandbox creation time;
* ``command`` (``tail -f /dev/null`` in Harbor-generated compose) is ignored:
  this provider execs commands per call, there is no long-lived workload;
* resource requests/limits come from the service's ``cpus``/``mem_limit``
  (Harbor passes task.toml values and override_* CLI flags through these).

Multi-service tasks (a service plus sidecars, e.g. workspace-plus with a
browser) are rejected with a clear message: this provider creates one sandbox
per sample and cannot share a network between them.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Mapping

# Writable + readable areas inside a Harbor/TB task sandbox. /app is the
# agent's workspace (image WORKDIR); /tests /solution /logs are Harbor's
# hardcoded verifier paths. /dev/null and /dev/urandom are device files a
# shell needs for redirects and R/PMT's randomness.
_DENY_ALL_POLICY: dict[str, Any] = {
    "version": 1,
    "filesystem_policy": {
        "include_workdir": True,
        "read_only": [
            "/bin", "/usr", "/lib", "/lib64", "/etc", "/opt", "/var", "/root", "/protected",
            "/dev/urandom",
        ],
        "read_write": [
            "/sandbox", "/tmp", "/app", "/tests", "/solution", "/logs",
            "/dev/null", "/dev/urandom",
        ],
    },
    "landlock": {"compatibility": "best_effort"},
    # no network_policies key => the gateway's default deny-all egress applies.
}


def is_compose(config: Any) -> bool:
    """True if the object looks like an Inspect ComposeConfig (has .services)."""
    services = getattr(config, "services", None)
    return isinstance(services, Mapping) and len(services) > 0


def _env_to_mapping(env: Any) -> dict[str, str]:
    if env is None:
        return {}
    if isinstance(env, Mapping):
        return {str(k): ("" if v is None else str(v)) for k, v in env.items()}
    out: dict[str, str] = {}
    for item in env:
        item = str(item)
        if "=" in item:
            key, value = item.split("=", 1)
            out[key] = value
        else:
            out[item] = os.environ.get(item, "")
    return out


def _mem_to_k8s(mem: Any) -> str | None:
    if mem is None:
        return None
    if isinstance(mem, (int, float)):  # bytes or Mi depending on source; treat < 2^20 as Mi
        value = int(mem)
        return f"{value}Mi" if value < 1024 * 1024 else str(value)
    text = str(mem).strip()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([kKmMgG]?[iI]?[bB]?)", text)
    if not match:
        return text  # already a k8s quantity; let the gateway validate it
    number, suffix = float(match.group(1)), match.group(2).lower()
    for scale, unit in (("gi", "Gi"), ("g", "Gi"), ("mi", "Mi"), ("m", "Mi"), ("ki", "Ki"), ("k", "Ki")):
        if suffix.startswith(scale):
            return f"{int(number)}{unit}"
    return f"{int(number)}Mi"


def _resources(service: Any) -> dict[str, dict[str, str]] | None:
    cpus, mem = getattr(service, "cpus", None), _mem_to_k8s(getattr(service, "mem_limit", None))
    if cpus is None and mem is None:
        return None
    res: dict[str, str] = {}
    if cpus is not None:
        cpu = float(cpus)
        res["cpu"] = str(int(cpu)) if cpu.is_integer() else str(cpu)
    if mem is not None:
        res["memory"] = mem
    return {"requests": dict(res), "limits": dict(res)}


def from_compose(spec: Any, *, policy_path_env: str = "OPENSHELL_K8S_POLICY") -> "OpenShellK8sConfig":  # noqa: F821
    from ._policy import policy_message
    from ._sandbox import OpenShellK8sConfig

    services = spec.services
    if len(services) != 1:
        names = ", ".join(sorted(services))
        raise ValueError(
            f"openshell-k8s supports single-service compose sandboxes only; "
            f"got {len(services)} services ({names}). Multi-service Harbor tasks "
            "(e.g. workspace-plus with a browser sidecar) are not supported."
        )
    (name, service), = services.items()

    build = getattr(service, "build", None)
    image = getattr(service, "image", None)
    if build is not None:
        raise ValueError(
            f"compose service {name!r} sets build:; openshell-k8s cannot build "
            "(no Docker/Podman in the sandbox). Use environment.docker_image, or "
            "build and mirror the image to a registry the cluster can pull."
        )
    if not image:
        raise ValueError(
            f"compose service {name!r} has no image and no build; "
            "a prebuilt, pullable image reference is required."
        )

    network_mode = (getattr(service, "network_mode", None) or "bridge").lower()
    if network_mode == "none":
        policy = policy_message(dict(_DENY_ALL_POLICY), source="<harbor no-network policy>")
    elif network_mode in ("bridge", "host"):
        override = os.environ.get(policy_path_env)
        if not override:
            raise ValueError(
                f"compose service {name!r} requests network_mode {network_mode!r}: "
                "OpenShell has no 'open internet' mode and this provider will not "
                "quietly grant one. Set OPENSHELL_K8S_POLICY=<policy.yaml> with the "
                "egress allowlist this task needs (for Terminal-Bench tasks the "
                "verifier usually needs pypi.org + files.pythonhosted.org; see "
                "README), or run a no-network task."
            )
        policy = Path(override)  # transport resolves paths via load_policy
        if not policy.exists():
            raise ValueError(f"{policy_path_env}={override} does not exist")
    else:
        raise ValueError(
            f"compose service {name!r} requests unknown network_mode {network_mode!r}; "
            "expected 'none' or 'bridge'."
        )

    config = OpenShellK8sConfig(
        image=image,
        workdir="/app",
        policy=policy,
        resources=_resources(service),
        environment=_env_to_mapping(getattr(service, "environment", None)) or None,
    )
    return config
