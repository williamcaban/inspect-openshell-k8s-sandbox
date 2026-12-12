# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: Apache-2.0

"""Shared fakes: no gateway, no network, no openshell SDK required."""

from __future__ import annotations

import inspect_ai.util as _util
import pytest
from inspect_ai.util import ExecResult


class FakeTransport:
    """Records transport calls; exec answers from a scripted queue."""

    name = "sdk"

    def __init__(self, max_stdin: int = 1024) -> None:
        self.max_stdin = max_stdin
        self.created: list[tuple[str, str, str | None]] = []
        self.deleted: list[str] = []
        self.exec_calls: list[dict] = []
        self._exec_results: list[ExecResult] = []
        self.scripted_mkdir_ok = True

    # queue an ExecResult for the next exec call
    def push_exec(self, result: ExecResult) -> None:
        self._exec_results.append(result)

    async def task_init(self) -> None:
        return None

    async def create(self, name: str, image: str, policy: str | None) -> None:
        self.created.append((name, image, policy))

    async def exec(self, name, argv, *, stdin=None, env=None, timeout=None):
        self.exec_calls.append({"name": name, "argv": argv, "stdin": stdin, "env": env, "timeout": timeout})
        if self._exec_results:
            return self._exec_results.pop(0)
        # default: succeed with empty output
        return ExecResult(success=True, returncode=0, stdout="", stderr="")

    async def delete(self, name: str) -> None:
        self.deleted.append(name)

    def shell_command(self, name: str) -> str:
        return f"openshell sandbox exec -n {name} --tty -- /bin/bash"


@pytest.fixture
def fake_transport() -> FakeTransport:
    return FakeTransport()
