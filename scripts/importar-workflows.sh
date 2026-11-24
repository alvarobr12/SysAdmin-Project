#!/usr/bin/env bash
# Importa (o actualiza) los workflows de n8n/workflows y los activa.
set -euo pipefail
cd "$(dirname "$0")/.."
docker exec n8n n8n import:workflow --separate --input=/workflows
for id in alertasSlack0001 monEscalado00001 monAutoheal00001 monInforme000001 monSlackInter001 monMensual000001; do
  docker exec n8n n8n update:workflow --id="$id" --active=true >/dev/null
done
docker compose restart n8n >/dev/null
echo "Workflows importados y activados. Abre http://localhost:5678"
