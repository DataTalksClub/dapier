#!/usr/bin/env bash
# switch.sh FOLDER VERSION: run by deploy.sh as root on the host, where the images and FOLDER/compose.new are ready.
# It moves the services to VERSION without a gap in the API: a second API answers while the first is replaced.
set -euo pipefail
cd "$1"; version=$2
old=$(sed -n 's/^DAPIER_VERSION=//p' host.env)
[ "$old" = "$version" ] || docker tag "dapier-render-box:$old" "dapier-render-box:$version"

next() { DAPIER_VERSION=$version docker compose --env-file host.env -f compose.new --profile switch "$@"; }
if ! next up -d --wait --wait-timeout 120 dapier-api-next; then
    next logs --no-log-prefix --tail 20 dapier-api-next || true
    next rm -sf dapier-api-next
    echo "The new API does not start. Dapier still runs $old."
    exit 1
fi

cp compose.yml compose.previous; mv compose.new compose.yml
sed -i "s/^DAPIER_VERSION=.*/DAPIER_VERSION=$version/" host.env
all() { docker compose --env-file host.env --profile alarms --profile bridges "$@"; }
if ! { all up -d --wait --wait-timeout 180 dapier-api && all up -d --wait --wait-timeout 180; }; then
    echo "A service of $version is not healthy. dapier-api-next still answers. Deploy $old to go back."
    exit 1
fi
docker compose --env-file host.env --profile switch rm -sf dapier-api-next
echo "Dapier $old -> $version"
