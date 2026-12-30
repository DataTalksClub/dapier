#!/usr/bin/env bash
# run.sh VERSION FOLDER: start compose.yml as it is, against a throwaway PostgreSQL and a fake AWS
# on a network without internet, with made-up settings and data. FOLDER must not exist yet.
# Everything has the prefix dapier-smoke. Take it down with down.sh.
set -euo pipefail
version=$1; folder=$2; here=$(cd "$(dirname "$0")" && pwd); repo=$(cd "$here/../../.." && pwd)
mkdir "$folder"
docker network create --internal --ipv6 dapier-smoke >/dev/null
docker build -q -t dapier-smoke-aws - >/dev/null <<'IMAGE'
FROM python:3.12-slim-bookworm
RUN pip install --no-cache-dir "moto[server,s3,sqs,ses,sts,dynamodb]==5.*"
IMAGE
docker run -d --name dapier-smoke-aws --network dapier-smoke dapier-smoke-aws moto_server -H 0.0.0.0 -p 5000 >/dev/null
docker run -d --name dapier-smoke-pg --network dapier-smoke -e POSTGRES_PASSWORD=smoke postgres:16 >/dev/null
until docker exec dapier-smoke-pg psql -h 127.0.0.1 -U postgres -c 'select 1' >/dev/null 2>&1; do sleep 0.5; done
tool() { docker run --rm --user 0 --network dapier-smoke -v "$repo/tools:/app/tools:ro" -v "$here:/smoke:ro" -v "$repo/deploy:/deploy:ro" \
    -v "$folder:/out" -e PYTHONPATH=/app "$@"; }
tool "dapier-host:$version" python /smoke/seed.py "$version" "$folder"
compose() { docker compose --env-file "$folder/host.env" -p dapier-smoke -f "$here/../compose.yml" "$@"; }
compose --profile alarms --profile bridges up -d --wait --wait-timeout 180
tool -e SMOKE_TOKENS=/out/tokens.json "dapier-host:$version" python /smoke/check.py
# A killed service must replace its socket, and all of them must survive a database restart.
docker kill dapier-smoke-dapier-worker-calls-1 dapier-smoke-dapier-render-box-1 >/dev/null
docker restart -t 5 dapier-smoke-pg >/dev/null
compose --profile alarms --profile bridges up -d --wait --wait-timeout 120 2>/dev/null
tool -e SMOKE_TOKENS=/out/tokens.json "dapier-host:$version" python /smoke/check.py again
# The API reaches the worker through the socket: right user, open credentials, known operation.
docker exec -i dapier-smoke-dapier-api-1 python - <<'PY'
import json
from src.dapier.engine import rpc_socket
reply = rpc_socket.request("/run/dapier-rpc/worker", json.dumps({"dapier_rpc": "connection-token", "connection_id": "none"}).encode())
print("worker call answered:", reply)
assert "rpc_error" in reply and reply["rpc_error"] != "Unknown worker operation"
PY
compose --profile alarms --profile bridges ps -a --format '{{.Service}} {{.Status}}'
