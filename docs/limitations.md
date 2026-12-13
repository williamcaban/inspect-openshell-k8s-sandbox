# Limitations (OpenShell Kubernetes driver)

These are properties of OpenShell, not of this package; they drive most of the
usage patterns in the README.

- Sandboxes run as an arbitrary high UID with `runAsNonRoot: true` hardcoded by the
  Kubernetes driver, all capabilities dropped, `supplementalGroupsPolicy: Strict`,
  seccomp `RuntimeDefault`. There is no root path. Anything the task needs to install
  or build must be baked into the image at build time.
- `/` is not writable for the sandbox user. Only directories that are writable in
  the image (or covered by the policy's `read_write` list, e.g. `/sandbox`, `/tmp`,
  `/app`, `/tests`, `/solution`, `/logs`) can be written. Prebuilt images that assume
  a root agent fail as-is; they need a one-layer re-cut (`chmod -R a+rwX` or
  task-specific installs baked in).
- The Landlock allowlist denies everything it does not cover, including reads;
  allow common read-only roots (`/bin`, `/usr`, `/lib*`, `/etc`, `/opt`, `/var`,
  `/fonts` if the image ships fonts) explicitly.
- Binary identity enforcement: an allow rule only passes when the **socket-owning**
  process's resolved path is allowlisted. For example, `git clone` spawns
  `/usr/lib/git-core/git-remote-https` (a symlink to `git-remote-http`); the
  supervisor resolves with `readlink -f`, so allowlist the resolved paths.
- `access: read-only` allows GET/HEAD only. git smart HTTP requires `POST
  .../git-upload-pack`, so `git clone`/`ls-remote` against a host need
  `access: read-write` on that host. `read-only` endpoints still work for plain
  downloads (PyPI, codeload, etc.).
- No nested containers, no `docker build`. Images must be pulled, not built, in the
  sandbox.
- The gateway enforces `max_exec_seconds` (exit code 124 after the limit). This
  package distinguishes a real 124 result from a timeout by elapsed time.
