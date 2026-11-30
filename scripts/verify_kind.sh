#!/usr/bin/env bash
set -euo pipefail

NS="intake-api"
API_KEY="ci-ephemeral-key-not-secret"

echo "=== 1. Apply namespace, ConfigMap, ephemeral Secret, Deployment, Service, HPA, NetworkPolicy ==="
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/configmap.yaml
kubectl -n "$NS" create secret generic intake-api-secret \
  --from-literal="INTAKE_API_KEY=${API_KEY}" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f k8s/deployment.yaml
kubectl apply -f k8s/service.yaml
kubectl apply -f k8s/hpa.yaml
kubectl apply -f k8s/networkpolicy.yaml

echo "=== 2. Wait for 2/2 replicas to pass readiness probes ==="
kubectl -n "$NS" rollout status deployment/intake-api --timeout=120s
kubectl -n "$NS" get pods -o wide

echo "=== 3. Verify API & least-privilege NetworkPolicy (authorized pod PASS, unauthorized pod BLOCKED) ==="
kubectl -n "$NS" run authorized-client --restart=Never --image=curlimages/curl:8.11.1 \
  --labels="role=intake-caller" \
  --overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":10001,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"authorized-client","image":"curlimages/curl:8.11.1","command":["sleep","300"],"securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}}}]}}'
kubectl -n "$NS" wait --for=condition=Ready pod/authorized-client --timeout=90s

# Valid health & readiness checks
kubectl -n "$NS" exec authorized-client -- curl -sf http://intake-api/healthz
kubectl -n "$NS" exec authorized-client -- curl -sf http://intake-api/readyz

# Auth enforcement: missing API key must return 401
UNAUTH_CODE=$(kubectl -n "$NS" exec authorized-client -- curl -s -o /dev/null -w "%{http_code}" -X POST http://intake-api/validate -H "Content-Type: application/json" -d '{}')
echo "Missing API key HTTP status: $UNAUTH_CODE"
test "$UNAUTH_CODE" = "401"

# Valid intake payload returns 201
VALID_CODE=$(kubectl -n "$NS" exec authorized-client -- curl -s -o /dev/null -w "%{http_code}" -X POST http://intake-api/validate \
  -H "Content-Type: application/json" -H "X-API-Key: ${API_KEY}" \
  -d '{"full_name":"Jordan Example","email":"jordan@example.com","phone":"312-555-0142","service_type":"physical_therapy","preferred_date":"2030-01-15"}')
echo "Valid intake HTTP status: $VALID_CODE"
test "$VALID_CODE" = "201"

# Invalid intake payload returns 400
BAD_CODE=$(kubectl -n "$NS" exec authorized-client -- curl -s -o /dev/null -w "%{http_code}" -X POST http://intake-api/validate \
  -H "Content-Type: application/json" -H "X-API-Key: ${API_KEY}" \
  -d '{"full_name":"","email":"bad","phone":"123","service_type":"Wrong","preferred_date":"2020-01-01"}')
echo "Invalid intake HTTP status: $BAD_CODE"
test "$BAD_CODE" = "400"

# Unauthorized pod (missing role=intake-caller label) MUST be blocked by NetworkPolicy
kubectl -n "$NS" run rogue-client --restart=Never --image=curlimages/curl:8.11.1 \
  --overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":10001,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"rogue-client","image":"curlimages/curl:8.11.1","command":["sleep","120"],"securityContext":{"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}}}]}}'
kubectl -n "$NS" wait --for=condition=Ready pod/rogue-client --timeout=90s
if kubectl -n "$NS" exec rogue-client -- curl -sf --max-time 4 http://intake-api/healthz; then
  echo "FAIL: unauthorized pod reached intake-api despite NetworkPolicy!" >&2
  exit 1
else
  echo "PASS: NetworkPolicy blocked unauthorized pod as expected."
fi
kubectl -n "$NS" delete pod rogue-client --ignore-not-found

echo "=== 4. Self-Healing Proof: delete one pod and verify Deployment replaces it with 2/2 ready ==="
VICTIM=$(kubectl -n "$NS" get pods -l app=intake-api -o jsonpath='{.items[0].metadata.name}')
echo "Deleting pod $VICTIM ..."
kubectl -n "$NS" delete pod "$VICTIM" --wait=true
kubectl -n "$NS" rollout status deployment/intake-api --timeout=90s
if kubectl -n "$NS" get pod "$VICTIM" >/dev/null 2>&1; then
  echo "FAIL: deleted pod $VICTIM still exists!" >&2
  exit 1
fi
READY_COUNT=$(kubectl -n "$NS" get deployment intake-api -o jsonpath='{.status.readyReplicas}')
echo "Ready replicas after pod replacement: $READY_COUNT"
test "$READY_COUNT" -ge 2

echo "=== 5. HorizontalPodAutoscaler Load Test (enable /work for CI test, expect 2 -> 3+ replicas) ==="
kubectl -n "$NS" patch configmap intake-api-config --type merge -p '{"data":{"ENABLE_LOAD_TEST":"true"}}'
kubectl -n "$NS" rollout restart deployment/intake-api
kubectl -n "$NS" rollout status deployment/intake-api --timeout=90s

# Drive concurrent CPU load through the authorized pod (authenticated with X-API-Key)
kubectl -n "$NS" exec authorized-client -- sh -c "
  for w in 1 2 3 4 5 6; do
    (for i in \$(seq 1 80); do curl -s -H 'X-API-Key: ${API_KEY}' 'http://intake-api/work?rounds=120000' >/dev/null; done) &
  done
  wait
" &
LOAD_PID=$!

SCALED=0
for attempt in $(seq 1 24); do
  REPLICAS=$(kubectl -n "$NS" get hpa intake-api-hpa -o jsonpath='{.status.currentReplicas}' 2>/dev/null || echo 0)
  DESIRED=$(kubectl -n "$NS" get hpa intake-api-hpa -o jsonpath='{.status.desiredReplicas}' 2>/dev/null || echo 0)
  echo "HPA poll ${attempt}: currentReplicas=${REPLICAS}, desiredReplicas=${DESIRED}"
  if [ "${DESIRED:-0}" -ge 3 ] || [ "${REPLICAS:-0}" -ge 3 ]; then
    SCALED=1
    break
  fi
  sleep 5
done

wait "$LOAD_PID" || true
kubectl -n "$NS" get hpa,pods -o wide
kubectl -n "$NS" delete pod authorized-client --ignore-not-found

if [ "$SCALED" -ne 1 ]; then
  echo "FAIL: HPA did not scale above 2 replicas under load." >&2
  kubectl -n "$NS" describe hpa intake-api-hpa
  exit 1
fi

echo "PASS: All Kubernetes verification checks succeeded (probes, auth, NetworkPolicy, self-healing, HPA scale-up)."
