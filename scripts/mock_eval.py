# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: Apache-2.0

"""Mock-model Inspect eval proving the provider end to end.

A custom solver runs `echo <marker>` inside the sandbox and sets the model
output to its stdout; the scorer checks the marker came back. Exercises the
full Inspect path: task_init → sample_init → sandbox().exec → scorer →
sample_cleanup, with no real model.

Run (with an openshell-k8s.yaml pointing at a gateway):
    inspect eval scripts/mock_eval.py --sandbox openshell-k8s \
        --sandbox-config /path/to/openshell-k8s.yaml --model mockllm/model
"""

from inspect_ai import Task, task
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.scorer import includes
from inspect_ai.solver import solver
from inspect_ai.util import sandbox

MARKER = "openshell-k8s-ok"


@solver
def sandbox_probe():
    async def solve(state, generate):
        result = await sandbox().exec(["bash", "-c", f"echo {MARKER} && id -u"], timeout=30)
        state.output.completion = result.stdout.strip()
        return state

    return solve


@task
def openshell_k8s_smoke():
    return Task(
        dataset=MemoryDataset([Sample(input="probe", target=MARKER)]),
        solver=sandbox_probe(),
        scorer=includes(MARKER),
    )
