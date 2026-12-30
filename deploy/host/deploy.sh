#!/usr/bin/env bash
# deploy.sh SSH_HOST [COMMIT]: build the application image of a pushed commit on the host and
# switch to it. The folder there is /opt/dapier-host (README.md). Undo it with the previous commit.
# The API answers throughout (switch.sh). It keeps the render box, whose image changes only with
# banner-generator, and changes no database.
set -euo pipefail
host=$1; commit=$(git rev-parse --short=7 "${2:-HEAD}")
git fetch -q origin
[ -n "$(git branch -r --contains "$commit")" ] || { echo "Push $commit first"; exit 1; }
git archive "$commit" | ssh "$host" "sudo docker build -q -f deploy/host/Dockerfile -t dapier-host:$commit -"
git show "$commit:deploy/host/compose.yml" | ssh "$host" "sudo tee /opt/dapier-host/compose.new >/dev/null"
git show "$commit:deploy/host/switch.sh" | ssh "$host" "sudo tee /opt/dapier-host/switch.sh >/dev/null"
ssh -n "$host" "sudo bash /opt/dapier-host/switch.sh /opt/dapier-host $commit"
