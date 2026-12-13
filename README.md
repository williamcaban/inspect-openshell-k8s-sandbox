# inspect-openshell-k8s-sandbox

An [NVIDIA OpenShell](https://github.com/NVIDIA/OpenShell) sandbox environment for
[Inspect AI](https://inspect.aisi.org.uk/), built for OpenShell's **Kubernetes compute
driver** (tested on OpenShift 4.22 with the OpenShell 0.1.9 gateway and Helm chart).

Each Inspect sample gets its own OpenShell sandbox: a pod created by the gateway,
governed by kernel-enforced policy (Landlock filesystem policy, network policy,
seccomp), with credentials that only work at approved endpoints. Inspect tasks need no
change beyond `sandbox="openshell-k8s"`.

This package is **not** the same as
[`inspect-openshell-sandbox`](https://github.com/32bitsret/inspect-openshell-sandbox)
(`sandbox="openshell"`), which shells out to the `openshell` CLI and is driver-agnostic.
This one talks to the gateway over gRPC with the OpenShell Python SDK, is Kubernetes
focused, and adds the two config keys the Kubernetes driver needs
(`runtime_class`, `resources`).

## Status

0.1.0, alpha. Verified against OpenShell 0.1.11 and 0.1.12 (gateway, Kubernetes
driver, OpenShift 4.22, OVN-Kubernetes): smoke run and one mock-model Inspect eval pass.

## Install

```bash
uv pip install inspect-openshell-k8s-sandbox
# or, from a checkout of this repo:
uv pip install -e .
```

The OpenShell Python SDK (`openshell` on PyPI, 0.1.12+, Python 3.11+) is installed
automatically as a dependency.

The gateway connection works one of three ways:

- **Registered gateway** (laptop/host): `openshell gateway add <url> --name <name>`,
  then set `gateway: <name>` or rely on the active gateway. Credentials come from
  `~/.config/openshell/gateways/<name>` (mTLS bundle or OIDC as registered).
- **Direct endpoint** (inside a pod): set `endpoint: host:port` and `tls:` with the
  mTLS files, as below. No `openshell` binary and no registered gateway are needed.
- **Env-var endpoint** (in-cluster, no config file): set `OPENSHELL_K8S_ENDPOINT`
  (`host:port`) plus `OPENSHELL_K8S_TLS_CA`, `OPENSHELL_K8S_TLS_CERT` and
  `OPENSHELL_K8S_TLS_KEY` (e.g. from a mounted Secret). This wins over a registered
  gateway and is the recommended shape for eval-hub adapter pods.

## Config

`openshell-k8s.yaml` beside the task file. All keys optional:

```yaml
image: python:3.12-slim   # OCI image for the sandbox pod; must be pullable by the nodes
workdir: /sandbox         # where sample files land; must be writable by the sandbox user
policy: policy.yaml       # OpenShell policy YAML; converted to the gateway's SandboxPolicy
gateway: null             # registered gateway name; default is the active gateway
workspace: default        # named OpenShell workspace
endpoint: null            # gRPC host:port, alternative to a registered gateway
tls:                      # with `endpoint`: mTLS files (relative to this file)
  ca: ca.crt
  cert: tls.crt
  key: tls.key
max_exec_seconds: 3600    # ceiling for a command with no timeout of its own
runtime_class: kata       # Kubernetes RuntimeClass for the sandbox pod
resources:                # Kubernetes requests/limits for the sandbox container
  requests: {cpu: 2, memory: 3Gi}
  limits:   {cpu: 2, memory: 3Gi}
environment:              # extra env vars for the sandbox runtime
  HF_HUB_OFFLINE: "1"
hide_env: [OPENSHELL_SANDBOX]   # unset in the agent's shell; [] to keep
```

Notes:

- `runtime_class` requires the cluster operator to admit the RuntimeClass:
  `kubectl label runtimeclass kata openshell.ai/sandbox-attachable=true` (the label is
  the gateway default; on OpenShift use `oc` and check `resource_admission.required_labels`).
  Without the label, create fails with that instruction in the message.
- `resources` quantities are sent to the driver as strings (`cpu: 2` becomes `"2"`).
- `policy` files use the documented OpenShell policy YAML schema
  (`filesystem_policy`, `network_policies`, ...). They are converted to the gateway's
  `SandboxPolicy` message; unknown fields or enum values are rejected with their path.
  Policies that cannot be converted fail at `task_init`, before any sandbox is created.
- A CLI-only convenience (`build:`, `create_args`, `exec_args`) does not exist here:
  sandboxes are pods, not local containers. Prebuild and push the image instead.
- The gateway enforces `max_exec_seconds` (exit code 124 after the limit). This package
  distinguishes a real 124 result from a timeout by elapsed time.
- Every sandbox this provider creates carries the label
  `inspect-openshell-k8s-sandbox=1`, so interrupted runs can be swept with
  `openshell sandbox list`.

## Use

```python
from inspect_ai import Task, task
from inspect_ai.dataset import example_dataset
from inspect_ai.model import GenerateConfig
from inspect_ai.scorer import includes
from inspect_ai.solver import generate

@task
def example():
    return Task(
        dataset=...,
        solver=generate(),
        scorer=includes(),
        sandbox=("openshell-k8s", "openshell-k8s.yaml"),
    )
```

Or from the CLI: `inspect eval my_task.py --sandbox openshell-k8s --model ...`.

## Harbor tasks (inspect-harbor)

`inspect-harbor` delivers every sample as a `ComposeConfig` sandbox spec, built
from the task's `environment/` (Dockerfile or docker-compose.yaml). This
provider accepts that spec directly (single-service, prebuilt images only):

```bash
inspect eval inspect_harbor/terminal_bench_2 -T sandbox_env_name=openshell-k8s --model mockllm/model
```

Rules and caveats (enforced in code, not documentation):

- single service per sandbox — multi-service tasks (sidecars, e.g. workspace-plus
  with a browser) are rejected with the service names;
- the service must reference a **prebuilt image** (`environment.docker_image`);
  `build:` is rejected — this provider cannot build images. Mirror task images
  to a registry the cluster nodes can pull;
- `network_mode: none` runs with a deny-all-egress policy generated in code
  (no `network_policies` key at all);
- `network_mode: bridge` (the Harbor default for `allow_internet` tasks) fails
  **closed** unless you set `OPENSHELL_K8S_POLICY=<policy.yaml>` with the
  allowlist the task needs. OpenShell has no open-internet mode, and this
  provider will not grant one implicitly. For Terminal-Bench tasks the
  verifier typically needs `pypi.org` and `files.pythonhosted.org` (and
  `github.com`/`release-assets.githubusercontent.com` if `uv` must download a
  CPython); `archive.ubuntu.com` cannot be used anyway because sandboxed
  agents are not root;
- `command` (`tail -f /dev/null`) is ignored — execs are per-call;
- `cpus` / `mem_limit` become the sandbox's Kubernetes requests and limits.

## Contents

- `src/inspect_openshell_k8s_sandbox/_sandbox.py` — the Inspect provider (`@sandboxenv("openshell-k8s")`)
- `src/inspect_openshell_k8s_sandbox/_transport.py` — gRPC transport, Kubernetes template keys
- `src/inspect_openshell_k8s_sandbox/_policy.py` — policy YAML → `SandboxPolicy` conversion
- `tests/` — unit tests with a fake transport/client (no gateway needed)
- `scripts/smoke.py` — smoke run against a real gateway

## Contributing

Issues and PRs welcome. `uv pip install -e '.[dev]'`, then `pytest`.

## License

Apache-2.0, except the files derived from
[`inspect-openshell-sandbox`](https://github.com/32bitsret/inspect-openshell-sandbox)
(MIT, Copyright (c) 2026 Retnan Daser), which remain MIT:

| File | License |
|---|---|
| `src/inspect_openshell_k8s_sandbox/_sandbox.py` | MIT |
| `src/inspect_openshell_k8s_sandbox/_transport.py` | MIT |
| `src/inspect_openshell_k8s_sandbox/_policy.py` | MIT |
| everything else | Apache-2.0 (`LICENSE`), MIT for the derived files (`LICENSE-MIT`) |

Derived files carry SPDX headers naming both copyrights.
