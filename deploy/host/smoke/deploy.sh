#!/usr/bin/env bash
# deploy.sh VERSION FOLDER, after run.sh: replace the services under load behind the real Traefik
# configuration, first with switch.sh, then the plain way to show that the load notices a gap.
set -euo pipefail
version=$1; folder=$2; here=$(cd "$(dirname "$0")" && pwd); export COMPOSE_PROJECT_NAME=dapier-smoke
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=dapier.dtcdev.click -keyout "$folder/tls.key" -out "$folder/tls.crt" 2>/dev/null
chmod 644 "$folder/tls.key"
mkdir -p "$folder/route"
# A test has no resolver, so it brings its own certificate.
sed -e 's#API_ADDRESS#dapier-api:8080#' -e '/certResolver:/d' "$here/../traefik-dapier.yml" > "$folder/route/dapier.yml"
printf '  certificates:\n    - certFile: /smoke/tls.crt\n      keyFile: /smoke/tls.key\n' >> "$folder/route/dapier.yml"
docker run -d --name dapier-smoke-proxy --network dapier-smoke --network-alias dapier.dtcdev.click -v "$folder:/smoke:ro" traefik:v3.7 \
    --entrypoints.http.address=:80 --entrypoints.https.address=:443 --providers.file.directory=/smoke/route >/dev/null
address=$(docker inspect dapier-smoke-proxy --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}')
sed -i '/^DAPIER_ROUTE_FILE=\|^DAPIER_PROXY=/d' "$folder/host.env"
printf 'DAPIER_ROUTE_FILE=%s\nDAPIER_PROXY=%s\n' "$folder/route/dapier.yml" "$address:443" >> "$folder/host.env"
find "$folder" -maxdepth 1 -name "stop-*" -delete
load() { docker run --rm --name dapier-smoke-load --user 0 --network dapier-smoke -v "$here:/smoke:ro" -v "$folder:/out" \
    "dapier-host:$version" python /smoke/load.py "$1"; }
under_load() { name=$1; shift; load "$name" & sleep 4; "$@"; sleep 2; touch "$folder/stop-$name"; wait $!; }
docker tag "dapier-host:$version" "dapier-host:$version-new"
# The running render box has lost the name it was started with.
docker tag "dapier-render-box:$version" "dapier-render-box:$version-other"; docker rmi "dapier-render-box:$version" >/dev/null
cp "$here/../compose.yml" "$folder/compose.yml"; cp "$here/../compose.yml" "$folder/compose.new"
status=0; under_load switch "$here/../switch.sh" "$folder" "$version-new" || status=$?
compose() { docker compose --env-file "$folder/host.env" -f "$folder/compose.yml" "$@"; }
if under_load plain compose up -d --force-recreate --wait dapier-api; then echo "the load does not notice a gap"; status=1; fi
docker rm -f dapier-smoke-proxy >/dev/null
[ "$status" = 0 ] && echo "deploy under load: ok"
exit "$status"
