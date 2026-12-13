# Harbor tasks (inspect-harbor)

[`inspect-harbor`](https://github.com/meridianlabs-ai/inspect_harbor) delivers every
sample as a `ComposeConfig` sandbox spec, built from the task's `environment/`
(Dockerfile or docker-compose.yaml). This provider accepts that spec directly
(single-service, prebuilt images only):

```bash
inspect eval inspect_harbor/terminal_bench_2 -T sandbox_env_name=openshell-k8s --model mockllm/model
```

Compose configs survive `inspect log dump` (and `--header-only`): the provider
implements `config_deserialize`, so logs for compose-backed samples are readable.

## Rules (enforced in code, not in documentation)

- Single service per sandbox: multi-service tasks (sidecars, e.g. workspace-plus with a
  browser) are rejected with the service names.
- The service must reference a **prebuilt image** (`environment.docker_image`);
  `build:` is rejected: this provider cannot build images. Mirror task images
  to a registry the cluster nodes can pull.
- `network_mode: none` runs with a deny-all-egress policy generated in code
  (no `network_policies` key at all).
- `network_mode: bridge` (the Harbor default for `allow_internet` tasks) fails
  **closed** unless you set `OPENSHELL_K8S_POLICY=<policy.yaml>` with the allowlist
  the task needs. OpenShell has no open-internet mode, and this provider will not
  grant one implicitly. Terminal-Bench tasks typically need `pypi.org` and
  `files.pythonhosted.org` (and `github.com` / `release-assets.githubusercontent.com`
  if `uv` must download a CPython). `archive.ubuntu.com` cannot be used anyway,
  because sandboxed agents are not root.
- `command` (`tail -f /dev/null`) is ignored: execs are per-call.
- `cpus` / `mem_limit` become the sandbox's Kubernetes requests and limits.

## A working allowlist policy (Terminal-Bench-style tasks)

```yaml
version: 1
filesystem_policy:
  include_workdir: true
  read_only: [/bin, /usr, /lib, /lib64, /etc, /opt, /var, /root, /home, /fonts, /dev/urandom]
  read_write: [/sandbox, /tmp, /app, /tests, /solution, /logs, /dev/null, /dev/urandom]
landlock:
  compatibility: best_effort
network_policies:
  pypi-and-python-builds:
    name: pypi-and-python-builds
    endpoints:
      - { host: pypi.org, port: 443, protocol: rest, enforcement: enforce, access: read-only }
      - { host: files.pythonhosted.org, port: 443, protocol: rest, enforcement: enforce, access: read-only }
      # git smart HTTP needs POST .../git-upload-pack; read-only (GET/HEAD) 403s
      - { host: github.com, port: 443, protocol: rest, enforcement: enforce, access: read-write }
      - { host: codeload.github.com, port: 443, protocol: rest, enforcement: enforce, access: read-only }
      - { host: raw.githubusercontent.com, port: 443, protocol: rest, enforcement: enforce, access: read-only }
      - { host: astral.sh, port: 443, protocol: rest, enforcement: enforce, access: read-only }
      - { host: release-assets.githubusercontent.com, port: 443, protocol: rest, enforcement: enforce, access: read-only }
      - { host: objects.githubusercontent.com, port: 443, protocol: rest, enforcement: enforce, access: read-only }
    binaries:
      - { path: /usr/local/bin/uv }
      - { path: /usr/local/bin/uvx }
      - { path: /usr/bin/curl }
      - { path: /usr/bin/git }
      - { path: /usr/local/bin/git }
      - { path: /usr/lib/git-core/git-remote-http }
      - { path: /usr/lib/git-core/git-remote-https }
      - { path: /usr/lib/git-core/git-remote-ftp }
      - { path: /usr/lib/git-core/git-remote-ftps }
      - { path: /usr/lib/git-core/git-remote-ext }
      - { path: /usr/lib/git-core/git-remote-fd }
```

Two non-obvious points:

1. **Binary identity is enforced on the socket-owning process, with `readlink -f`.**
   Debian/Ubuntu git delegates HTTPS to `/usr/lib/git-core/git-remote-https`, which is a
   symlink to `git-remote-http`. The supervisor resolves it, so allowlist the resolved
   path. `git-remote-https` is listed too for other layouts. Allowlisting `/usr/bin/git`
   alone is not enough.
2. **`access: read-only` allows GET/HEAD only.** git smart HTTP does
   `GET .../info/refs?service=git-upload-pack` (passes) and then
   `POST .../git-upload-pack` (403). Hosts git clones from need `read-write`. Plain
   downloads stay `read-only`.

## Memory clamp

`inspect-harbor` clamps task memory to a 6 GiB minimum (`MIN_MEMORY_MB = 6144`),
which can exceed what your nodes tolerate. Override with a `mem_limit` in the
compose spec, or pass the task argument your harness exposes (for example
`-T override_memory_mb=512` in a wrapper task around `harbor_task_to_sample`).

See [benchmarks.md](benchmarks.md) for the verified task results and the
derived-image pattern.
