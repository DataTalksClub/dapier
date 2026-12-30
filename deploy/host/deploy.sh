#!/usr/bin/env bash
# deploy.sh SSH_HOST [COMMIT]: build the application image of a pushed commit on the host and
# switch to it. The folder there is /opt/dapier-host (README.md). Undo it with the previous commit.
# It keeps the render box, whose image changes only with banner-generator, and changes no database.
set -euo pipefail
host=$1; commit=$(git rev-parse --short=7 "${2:-HEAD}")
git fetch -q origin
[ -n "$(git branch -r --contains "$commit")" ] || { echo "Push $commit first"; exit 1; }
git archive "$commit" | ssh "$host" "sudo docker build -q -f deploy/host/Dockerfile -t dapier-host:$commit -"
git show "$commit:deploy/host/compose.yml" | ssh "$host" "sudo tee /opt/dapier-host/compose.new >/dev/null"
ssh "$host" bash -s "$commit" <<'REMOTE'
set -euo pipefail; cd /opt/dapier-host; commit=$1
old=$(sudo sed -n 's/^DAPIER_VERSION=//p' host.env)
[ "$old" = "$commit" ] || sudo docker tag "dapier-render-box:$old" "dapier-render-box:$commit"
sudo cp compose.yml compose.previous; sudo mv compose.new compose.yml
sudo sed -i "s/^DAPIER_VERSION=.*/DAPIER_VERSION=$commit/" host.env
sudo docker compose --env-file host.env --profile alarms --profile bridges up -d --wait --wait-timeout 180
echo "Dapier $old -> $commit"
REMOTE
