# Kubernetes Self-Healing Intake Validation Service (`kind` + GitHub Actions, $0)

A containerized, fail-closed client intake validation API configured for Kubernetes with multi-replica self-healing, `liveness` and `readiness` probes, CPU/memory requests and limits, `ConfigMap`/`Secret` separation, CPU-driven `HorizontalPodAutoscaler`, and least-privilege `NetworkPolicy` — paired with a `$0` GitHub Actions `kind` CI workflow (avoiding `$72/mo` managed EKS control-plane fees).

> **Verified in GitHub Actions CI ([run #46701689410](https://github.com/MichaelMartiradonna/k8s-intake-service/actions/runs/46701689410)):** Both jobs passed on `main` — `unit-and-container-tests` (`12` Python unit/HTTP/kustomize tests + hardened read-only rootfs Docker container smoke test, `18s`) and `kind-e2e` (live `kind` cluster with Calico CNI + `metrics-server`, proving `/healthz`/`/readyz` probes, `401`/`201`/`400` API auth, Calico `NetworkPolicy` blocking an unlabeled pod with curl exit `28`, pod-kill self-healing back to `2/2` ready in `3s`, and HPA scaling `2 -> 4` `1/1 Running` pods at `344%/50%` CPU, `5m01s`).

## Architecture

```mermaid
flowchart LR
    AC["Authorized Pod<br/>label: role=intake-caller"] -- "Allowed TCP 8080<br/>(NetworkPolicy)" --> SVC["ClusterIP Service<br/>intake-api:80"]
    RC["Unlabeled Pod"] -. "Blocked by<br/>default-deny-all" .-> SVC
    SVC --> P1["Pod 1 (non-root, RO rootfs)<br/>/healthz · /readyz · /validate"]
    SVC --> P2["Pod 2 (non-root, RO rootfs)<br/>/healthz · /readyz · /validate"]
    HPA["HorizontalPodAutoscaler<br/>min 2 -> max 5 @ 50% CPU"] --> P1
    CM["ConfigMap + Secret<br/>(envFrom)"] --> P1
    CM --> P2
```

## Manifest Hardening Included

| Manifest | What It Proves |
|---|---|
| [k8s/namespace.yaml](k8s/namespace.yaml) | Dedicated `intake-api` namespace with Pod Security Admission (`restricted`) |
| [k8s/deployment.yaml](k8s/deployment.yaml) | 2 replicas, zero-downtime `RollingUpdate` (`maxUnavailable: 0`), `livenessProbe` (`/healthz`), `readinessProbe` (`/readyz`), `requests`/`limits`, non-root UID `10001`, `readOnlyRootFilesystem: true`, `capabilities.drop: [ALL]` |
| [k8s/configmap.yaml](k8s/configmap.yaml) & [k8s/secret.template.yaml](k8s/secret.template.yaml) | Clean config vs. secret separation (template only committed; never real credentials) |
| [k8s/hpa.yaml](k8s/hpa.yaml) | `autoscaling/v2` `HorizontalPodAutoscaler` scaling `2 -> 5` replicas at 50% CPU utilization |
| [k8s/networkpolicy.yaml](k8s/networkpolicy.yaml) | `default-deny-all` ingress/egress + least-privilege allowlist (`role: intake-caller` -> TCP `8080` + DNS `53` only) |
| [k8s/kind-config.yaml](k8s/kind-config.yaml) & [.github/workflows/kind-ci.yml](.github/workflows/kind-ci.yml) | Automated `$0` CI running Calico CNI + `metrics-server` on `kind` to prove probes, pod-kill self-healing, HPA scale-up, and live NetworkPolicy deny enforcement |

## Local Verification (Docker + Python)

```powershell
# 1. Run Python unit, live-HTTP, and offline kustomize manifest tests (12 tests)
python -m unittest discover -s app -p "test_*.py" -v

# 2. Build hardened image and run read-only rootfs container smoke test
docker build -t k8s-intake-service:local .
docker run -d --name intake-smoke -p 18080:8080 `
  -e REQUIRE_API_KEY=true `
  -e INTAKE_API_KEY=local-smoke-key `
  --read-only `
  k8s-intake-service:local

curl.exe -sf http://127.0.0.1:18080/healthz
curl.exe -sf http://127.0.0.1:18080/readyz
docker rm -f intake-smoke

# 3. Validate and render all Kubernetes manifests offline with kubectl kustomize
kubectl kustomize k8s | Out-Null; Write-Host "Kustomize render OK"
```

## Full `kind` Cluster Verification (Local or GitHub Actions CI)

With `kind` and `kubectl` installed (automated in [.github/workflows/kind-ci.yml](.github/workflows/kind-ci.yml)):

```bash
kind create cluster --config k8s/kind-config.yaml
kubectl apply -f https://raw.githubusercontent.com/projectcalico/calico/v3.29.1/manifests/calico.yaml
kind load docker-image k8s-intake-service:local --name intake-ci
bash scripts/verify_kind.sh
```
