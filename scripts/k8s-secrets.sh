#!/bin/sh
# Create the Kubernetes secrets from .env in the CURRENT kubectl context. Run once before `make deploy`.
set -eu
[ -f .env ] || { echo "run 'make up' or scripts/init-env.sh first"; exit 1; }
v() { grep "^$1=" .env | cut -d= -f2-; }
k="kubectl -n shortforge"
echo "Context: $(kubectl config current-context)"
kubectl apply -f deploy/k8s/namespace.yaml
$k create secret generic db --from-literal=POSTGRES_PASSWORD="$(v POSTGRES_PASSWORD)" \
  --from-literal=TEMPORAL_DB_PASSWORD="$(v TEMPORAL_DB_PASSWORD)" --from-literal=APP_DB_PASSWORD="$(v APP_DB_PASSWORD)" --dry-run=client -o yaml | kubectl apply -f -
$k create secret generic llm --from-literal=GEMINI_API_KEY="$(v GEMINI_API_KEY)" \
  --from-literal=ANTHROPIC_API_KEY="$(v ANTHROPIC_API_KEY)" --dry-run=client -o yaml | kubectl apply -f -
$k create secret generic app \
  --from-literal=SF_DATABASE_URL="postgresql+psycopg://shortforge_app:$(v APP_DB_PASSWORD)@db:5432/shortforge" \
  --from-literal=SF_SIGNING_KEY="$(v SF_SIGNING_KEY)" --from-literal=SF_AUDIT_KEY="$(v SF_AUDIT_KEY)" \
  --from-literal=SF_BOOTSTRAP_API_KEY="$(v SF_BOOTSTRAP_API_KEY)" \
  --from-literal=SF_GATEWAY_KEY="$(v SF_GATEWAY_KEY)" --from-literal=SF_HIGGSFIELD_KEY="$(v SF_HIGGSFIELD_KEY)" \
  --from-literal=SF_S3_ACCESS_KEY="$(v SF_S3_ACCESS_KEY)" --from-literal=SF_S3_SECRET_KEY="$(v SF_S3_SECRET_KEY)" \
  --dry-run=client -o yaml | kubectl apply -f -
