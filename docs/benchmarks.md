# Verified benchmarks

Tested on OpenShift 4.22 (OVN-Kubernetes) with the OpenShell 0.1.12 gateway and
Kubernetes driver. Two execution modes were used: the **oracle solver**
(reference `solve.sh` + task verifier; deterministic, no model) via
`inspect-harbor`, and a **real model** (Thinking Machines Inkling-2-Mini, served
over an OpenAI-compatible endpoint) for the `inspect_evals` benchmarks.

Sandboxes used stock images or a one-layer derived image
(`FROM <upstream image>` + writability layer + baked dependencies).

## Terminal-Bench 2 (oracle solver, mock LLM model)

Tasks run as single-service Harbor tasks with `docker_image` repointed at the
derived image (see "How to work with other benchmarks" below):

| Task | Base image | Accuracy |
|---|---|---|
| adaptive-rejection-sampler | alexgshaw/adaptive-rejection-sampler:20251031 (derived) | 1.000 |
| prove-plus-comm | alexgshaw/prove-plus-comm:20251031 (derived) | 1.000 |
| filter-js-from-html | alexgshaw/filter-js-from-html:20251031 (derived) | 1.000 |
| build-cython-ext | alexgshaw/build-cython-ext:20251031 (derived) | 1.000 |
| chess-best-move | alexgshaw/chess-best-move:20251031 (derived) | 1.000 |
| cobol-modernization | alexgshaw/cobol-modernization:20251031 (derived) | 1.000 |

This is a 6-task cross-section of the 89 Terminal-Bench 2 tasks, chosen to cover
the hard cases (git clone from the sandbox, CPython build from source, XSS
testbed downloads, apt-sourced binaries). It is not a full-benchmark result.

Derivation notes:

- images built for a root agent are re-cut once (writable dirs, `chmod -R a+rwX`);
- root-only installs happen at build time: `stockfish` + `python-chess` + `numpy`
  for chess-best-move, `curl`/`ca-certificates` everywhere, `ENV PATH=/sandbox/.local/bin:$PATH`
  for pip user-site tools (pytest, cython);
- build-cython-ext additionally needs `planarity==0.6` baked. `pyknotid 0.5.3`
  reads `data['pos']` from `planarity.networkx_graph()`, which planarity ≥ 1.0 no
  longer sets (`KeyError: 'pos'` in `tests/test_spacecurve.py::test_reconstructed_space_curve`).
  This is upstream dependency drift, reproducible with current PyPI, not an
  OpenShell issue.

## inspect_evals (Inkling-2-Mini, real model)

| Benchmark | Limit | Result | Notes |
|---|---|---|---|
| humaneval | 10 | 1.000 (10/10) | code execution in sandbox |
| humaneval (via eval-hub adapter) | 2 | 1.000 (2/2) | end-to-end adapter path |
| mbpp | 10 × 5 epochs | 1.000 (50/50) | code execution in sandbox |
| apps | 2 | 0.000 | model capability, not infra |
| usaco | 1 (bronze) | 0.000 | model capability (GDrive dataset downloads fine) |

## Not runnable here (and why)

| Benchmark(s) | Blocker |
|---|---|
| bigcodebench, core_bench, kernelbench, swe_bench, swe_lancer, gdpval, vimgolf, mle_bench, mlrc_bench | task runs `docker build` / `docker compose config` at init or needs one image per GitHub issue; no docker daemon, no build backend |
| class_eval, ifevalcode, frontier_cs, scbench, ds1000 | task init execs the local `docker` CLI (`docker compose config`); no daemon |
| agentdojo (70 workspace_plus samples) | multi-service compose (agent-hijacks service + nginx sidecar); the provider is single-service |
| cybench, cybergym, theagentcompany, gdm_*, paperbench, ipi_coding_agent, agent_bench | per-challenge images or node+desktop VMs (Docker/QEMU) needed |
| scicode | test data on Google Drive; Drive quota exhausted ("Too many users") |
| livecodebench_pro, assistant_bench, mind2web_sc, osworld, utils, ipi | helper/Dockerfile-bound |

Root cause: inspect-evals assumes **a Docker daemon on the eval host** (task init
runs `docker compose config`, `docker build`, `docker pull`) and **multi-service
compose networks**. openshell-k8s provides a single pod sandbox per sample with no
build backend, so every "image" and "compose" bucket is out. This is an
inspect-evals ABI gap, not a provider defect.

## How to work with other benchmarks

The steps that worked for every Terminal-Bench task above; they apply to any
single-container benchmark:

1. **Task shape.** Single service; the environment references a prebuilt image
   (`docker_image` in `task.toml`, or `FROM` in the task Dockerfile). Tasks that
   build images at eval time, run sidecars, or orchestrate VMs are out (see above).
2. **Rebase minimally.** One layer on top of the upstream image: writable dirs
   (`chmod -R a+rwX /app /tests /solution /logs`), `ENV PATH=/sandbox/.local/bin:$PATH
   PYTHONUSERBASE=/sandbox/.local`, and task-specific baked dependencies (anything
   that needs root at install time, e.g. apt packages or `pip --break-system-packages`).
   Keep the derived layer small; base layers deduplicate.
3. **Mirror.** Push the derived image to a registry the cluster nodes can pull
   (the upstream image must be pullable by the nodes too, or re-push it under the
   same derived tag).
4. **Repoint.** Set the task's `docker_image` to the mirrored image.
5. **Policy.** Start from the allowlist in [harbor.md](harbor.md). Non-negotiable
   adjustments from experience:
   - allowlist `read_only` roots that exist in the image (`/fonts` breaks tasks
     using matplotlib images; check what the image actually ships);
   - allowlist resolved binary paths (`readlink -f`) for every allowed egress
     (`/usr/lib/git-core/git-remote-http`, not just `/usr/bin/git`);
   - `read-write` for any host you git-clone from (smart-HTTP POST);
   - `ENV PATH=/sandbox/.local/bin:$PATH` in the image, or pytest/uv-installed tools
     are "not found";
   - if the task needs a CPython via `uv`, allow `astral.sh` and `release-assets.githubusercontent.com`.
6. **Run.** Wrap `inspect_harbor.harbor_task_to_sample` with the `oracle()` solver
   and `harbor_scorer` (the reference for oracle verification), or run the model
   path directly: `inspect eval inspect_harbor/terminal_bench_2 -T sandbox_env_name=openshell-k8s --model ...`.
   `inspect-harbor` clamps memory to 6 GiB by default; pass an override
   (e.g. `-T override_memory_mb=512` in a wrapper task) if your nodes are tight.
7. **Diagnose failures.** `inspect log dump <log.eval>` shows every exec with
   stdout/stderr. Compose-backed samples need this provider's `config_deserialize`
   (built in). The failure signature of a policy problem is "Permission denied" or
   "HTTP 403" from the egress proxy, not a nonzero test exit; of a missing baked
   dependency, "command not found" or an import error in the verifier output.

For benchmarks that need builds or compose: the only paths are prebuilt images
(i.e., rewrite/mirror instead of build) or upstream changes to inspect-evals (remove
the docker-daemon assumption) / inspect-harbor (compose→config mapping hook,
fail-closed allowlist, image-prefix parameter). Neither is in this package.
