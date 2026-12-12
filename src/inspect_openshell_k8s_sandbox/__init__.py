# Copyright (c) 2026 William Caban
# SPDX-License-Identifier: Apache-2.0

"""OpenShell (Kubernetes driver) sandbox environment for Inspect AI.

Use ``sandbox="openshell-k8s"`` in a Task, with an ``openshell-k8s.yaml``
next to the task file to choose the image, working directory, policy and
Kubernetes runtime settings.
"""

from ._sandbox import OpenShellK8sConfig, OpenShellK8sSandboxEnvironment

__all__ = ["OpenShellK8sConfig", "OpenShellK8sSandboxEnvironment"]
__version__ = "0.1.0"
