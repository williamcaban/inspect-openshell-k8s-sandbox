# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: Apache-2.0

"""Smoke run of the provider against a real OpenShell gateway.

Creates one sandbox, runs probes, writes/reads a >1 MiB file (chunked
transfer), checks the policy when --policy is given, and always deletes the
sandbox. Exits non-zero on any failure.

Example (direct endpoint, no registered gateway):

    python scripts/smoke.py \
        --endpoint openshell.apps.example.com:443 \
        --ca ca-bundle.crt --cert tls.crt --key tls.key \
        --policy scripts/smoke-policy.yaml
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from inspect_openshell_k8s_sandbox import OpenShellK8sConfig, OpenShellK8sSandboxEnvironment

PASS, FAIL = "PASS", "FAIL"


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"[{PASS if ok else FAIL}] {name}" + (f" — {detail}" if detail else ""))
    return ok


async def main_async(args: argparse.Namespace) -> int:
    config = OpenShellK8sConfig(
        image=args.image,
        policy=args.policy,
        endpoint=args.endpoint,
        tls={"ca": args.ca, "cert": args.cert, "key": args.key} if args.endpoint else None,
        gateway=args.gateway,
        runtime_class=args.runtime_class,
    )
    config.validate()
    transport = config.transport()
    results: list[bool] = []

    try:
        await transport.task_init()
        results.append(check("task_init/health", True))
    except Exception as exc:
        results.append(check("task_init/health", False, str(exc)))
        return report(results)

    name = f"insp-smoke-{uuid.uuid4().hex[:8]}"
    try:
        await transport.create(name, config.image, config.policy)
        results.append(check("create + wait_ready", True, name))
    except Exception as exc:
        results.append(check("create + wait_ready", False, str(exc)))
        return report(results)

    try:
        env = OpenShellK8sSandboxEnvironment(name, config, transport)

        r = await env._exec_raw(["id", "-u"], timeout=30)
        results.append(check("exec id -u", r.success, r.stdout.strip()))

        r = await env._exec_raw(["pwd"], timeout=30)
        results.append(check("default workdir is /sandbox", r.stdout.strip() == "/sandbox", r.stdout.strip()))

        r = await env._exec_raw(["test", "-w", "/sandbox"], timeout=30)
        results.append(check("/sandbox writable", r.success))

        r = await env._exec_raw(["bash", "-c", "exit 7"], timeout=30)
        results.append(check("exit code 7 propagates", r.returncode == 7))

        # egress: with the smoke policy only pypi is reachable; without a policy
        # the driver defaults are in effect (default deny seen on this gateway).
        fetch = (
            "import urllib.request,sys\n"
            "try:\n"
            "    urllib.request.urlopen(sys.argv[1], timeout=10); print('ok')\n"
            "except Exception:\n"
            "    print('blocked')\n"
        )
        r = await env._exec_raw(["python3", "-c", fetch, "https://pypi.org/simple/"], timeout=30)
        pypi = r.stdout.strip()
        if args.policy:
            results.append(check("pypi.org reachable (policy)", pypi == "ok", pypi))
        else:
            print(f"       pypi.org -> {pypi} (gateway default; no policy)")

        r = await env._exec_raw(["python3", "-c", fetch, "https://example.com"], timeout=30)
        results.append(check("example.com blocked", r.stdout.strip() == "blocked", r.stdout.strip()))

        r = await env._exec_raw(["bash", "-c", "head -c 16 /dev/urandom | wc -c"], timeout=30)
        results.append(check("/dev/urandom readable", r.stdout.strip() == "16"))

        payload = bytes(range(256)) * 8192  # 2 MiB
        await env.write_file("/sandbox/smoke.bin", payload)
        data = await env.read_file("/sandbox/smoke.bin", text=False)
        results.append(check("write/read 2 MiB roundtrip", data == payload, f"{len(data)} bytes"))
    finally:
        try:
            await transport.delete(name)
            print(f"[cleanup] sandbox {name} deleted")
        except Exception as exc:
            print(f"[cleanup] FAILED to delete {name}: {exc}")
            results.append(False)

    return report(results)


def report(results: list[bool]) -> int:
    ok = all(results)
    print(f"\nRESULT: {'PASS' if ok else 'FAIL'} ({sum(results)}/{len(results)} checks)")
    return 0 if ok else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", help="gRPC host:port (omit to use a registered gateway)")
    parser.add_argument("--gateway", help="registered gateway name (default: active gateway)")
    parser.add_argument("--ca", help="CA certificate path (with --endpoint)")
    parser.add_argument("--cert", help="client certificate path (with --endpoint)")
    parser.add_argument("--key", help="client key path (with --endpoint)")
    parser.add_argument("--image", default="registry.access.redhat.com/ubi9/python-312:latest")
    parser.add_argument("--policy", help="policy YAML to attach to the sandbox")
    parser.add_argument("--runtime-class", dest="runtime_class", help="kubernetes RuntimeClass (e.g. kata)")
    args = parser.parse_args()
    if bool(args.endpoint) != bool(args.ca and args.cert and args.key):
        parser.error("--endpoint needs --ca, --cert and --key together")
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
