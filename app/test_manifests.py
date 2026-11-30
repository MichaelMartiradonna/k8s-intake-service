"""Static policy & schema verification tests for k8s/ manifests and GitHub Actions CI."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
K8S_DIR = REPO_ROOT / "k8s"


class KubernetesManifestTests(unittest.TestCase):
    def test_kubectl_kustomize_renders_all_manifests_offline(self):
        proc = subprocess.run(
            ["kubectl", "kustomize", str(K8S_DIR)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"kubectl kustomize failed:\n{proc.stderr}")
        for expected in (
            "kind: Namespace",
            "kind: ConfigMap",
            "kind: Deployment",
            "kind: Service",
            "kind: HorizontalPodAutoscaler",
            "kind: NetworkPolicy",
            "name: default-deny-all",
            "name: intake-api-hpa",
        ):
            self.assertIn(expected, proc.stdout)

    def test_deployment_enforces_hardening_probes_and_limits(self):
        text = (K8S_DIR / "deployment.yaml").read_text(encoding="utf-8")
        for required_snippet in (
            "replicas: 2",
            "runAsNonRoot: true",
            "readOnlyRootFilesystem: true",
            "allowPrivilegeEscalation: false",
            "livenessProbe:",
            "readinessProbe:",
            "requests:",
            "limits:",
            "configMapRef:",
            "secretRef:",
        ):
            self.assertIn(required_snippet, text)

    def test_networkpolicy_has_default_deny_and_caller_allowlist(self):
        text = (K8S_DIR / "networkpolicy.yaml").read_text(encoding="utf-8")
        self.assertIn("name: default-deny-all", text)
        self.assertIn("role: intake-caller", text)
        self.assertIn("port: 8080", text)
        self.assertIn("port: 53", text)

    def test_secret_template_contains_placeholder_only(self):
        text = (K8S_DIR / "secret.template.yaml").read_text(encoding="utf-8")
        self.assertIn("replace-with-local-dev-key", text)
        self.assertNotIn("pat-", text)


if __name__ == "__main__":
    unittest.main()
