#!/usr/bin/env bash
# switch.sh FOLDER VERSION: run by deploy.sh as root on the host, where the images and FOLDER/compose.new are ready.
# It moves the services to VERSION without a gap in the API: a second API answers while the first is replaced.
# The proxy's route names the one that answers. A shared DNS name is not enough: the proxy then still
# meets the address of a container that is just going away, and about every second deploy lost a request.
set -euo pipefail
cd "$1"; version=$2
old=$(sed -n 's/^DAPIER_VERSION=//p' host.env)
# By its container, not by its name: a clean-up of unused images may leave the image only one of its names, any one.
box=$(docker compose --env-file host.env ps -aq dapier-render-box)
box=$(docker inspect -f '{{.Image}}' "$box")
docker tag "$box" "dapier-render-box:$old"  # For the way back.
docker tag "$box" "dapier-render-box:$version"

setting() { sed -n "s/^$1=//p" host.env; }
route_file=$(setting DAPIER_ROUTE_FILE); proxy=$(setting DAPIER_PROXY); proxy=${proxy:-127.0.0.1:443}
site=$(grep -om1 'Host(`[^`]*`)' "$route_file" | cut -d'`' -f2)

# Send the proxy's requests to service $1, and return when it is seen to do so.
route() {
    sed -i -E "s#http://dapier-api(-next)?:8080#http://$1:8080#" "$route_file"
    container=$(docker compose --env-file host.env --profile switch ps -q "$1")
    for _ in $(seq 60); do
        id=$(curl -sk -m 10 -o /dev/null -D - --connect-to "$site:443:$proxy" "https://$site/health" | tr -d '\r' | sed -n 's/^x-request-id: //Ip') || true
        sleep 0.5  # Also for a request that was on its way to the other one.
        if [ -n "$id" ] && docker logs --since 1m "$container" 2>&1 | grep -qF "$id"; then return 0; fi
    done
    echo "The proxy does not reach $1."
    return 1
}

next() { DAPIER_VERSION=$version docker compose --env-file host.env -f compose.new --profile switch "$@"; }
if ! next up -d --wait --wait-timeout 120 dapier-api-next; then
    next logs --no-log-prefix --tail 20 dapier-api-next || true
    next rm -sf dapier-api-next
    echo "The new API does not start. Dapier still runs $old."
    exit 1
fi

cp compose.yml compose.previous; mv compose.new compose.yml
if ! route dapier-api-next; then
    if route dapier-api; then docker compose --env-file host.env --profile switch rm -sf dapier-api-next; fi
    mv compose.previous compose.yml
    echo "Dapier still runs $old."
    exit 1
fi
sed -i "s/^DAPIER_VERSION=.*/DAPIER_VERSION=$version/" host.env
all() { docker compose --env-file host.env --profile alarms --profile bridges "$@"; }
if ! { all up -d --wait --wait-timeout 180 dapier-api && route dapier-api && all up -d --wait --wait-timeout 180; }; then
    echo "A service of $version is not healthy. dapier-api-next is still there. See $route_file for the API that answers, and deploy $old to go back."
    exit 1
fi
docker compose --env-file host.env --profile switch rm -sf dapier-api-next
echo "Dapier $old -> $version"
