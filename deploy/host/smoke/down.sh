#!/usr/bin/env bash
# down.sh FOLDER: stop the services as a deploy would, print how each one ended, remove everything.
set -euo pipefail
folder=$1; here=$(cd "$(dirname "$0")" && pwd)
compose() { docker compose --env-file "$folder/host.env" -p dapier-smoke -f "$here/../compose.yml" --profile alarms --profile bridges "$@"; }
time compose stop
for id in $(compose ps -aq); do
    docker inspect "$id" --format '{{.Name}} exit {{.State.ExitCode}} killed {{.State.OOMKilled}} restarts {{.RestartCount}}'
done
compose logs --no-color --no-log-prefix 2>/dev/null | grep -iE "traceback|error|failed" | sort | uniq -c | sort -rn | head -20 || true
compose down -v
docker rm -f -v dapier-smoke-pg dapier-smoke-aws
docker network rm dapier-smoke
docker rmi dapier-smoke-aws
