#!/usr/bin/env bash
# renew-certificates.sh SSH_HOST CA_FOLDER [--force]: renew the services' certificates for AWS.
# Run it every day on the machine that holds the CA. It acts when an installed certificate has less
# than 45 days left, and keeps the keys. CA_FOLDER has ca.pem, ca.key, ext.cnf and one NAME.csr for
# each identity. No service restarts: each reads its certificate again when its AWS session ends.
set -euo pipefail
host=$1; ca=$2; force=${3:-}; days=45
umask 077
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
remote() { ssh -o BatchMode=yes -o ConnectTimeout=20 "$host" sudo bash -s "$@"; }

# Put the certificate from standard input in place, prove it with a new AWS session, or put the old one back.
install_one() { # folder service serial
    { cat <<'REMOTE'
set -euo pipefail
folder=/opt/dapier-host/secrets/$1; service=$2; serial=$3; kept=/opt/dapier-host/certificates.previous
mkdir -p -m 700 "$kept"; cp -a "$folder/aws.crt" "$kept/$1.crt"
cat > "$kept/$1.new" <<'PEM'
REMOTE
    cat "$1"; cat <<'REMOTE'
PEM
[ "$(openssl x509 -in "$kept/$1.new" -noout -pubkey)" = "$(openssl x509 -in "$folder/aws.crt" -noout -pubkey)" ]
chown --reference="$folder/aws.crt" "$kept/$1.new"; chmod --reference="$folder/aws.crt" "$kept/$1.new"
mv "$kept/$1.new" "$folder/aws.crt"
container=$(docker ps -q --filter label=com.docker.compose.project=dapier --filter "label=com.docker.compose.service=$service")
# The name of a Roles Anywhere session is the serial number of its certificate.
arn=$(timeout 60 docker exec "$container" python -c 'import boto3; print(boto3.client("sts").get_caller_identity()["Arn"])' 2>&1 | grep . | tail -1) || true
case "${arn,,}" in
    arn:*"/${serial,,}") echo "$1: renewed, AWS accepts it" ;;
    *) cp -a "$kept/$1.crt" "$folder/aws.crt"; echo "$1: AWS does not accept the new certificate, the old one is back: ${arn:0:200}"; exit 1 ;;
esac
REMOTE
    } | remote "$2" "$3" "$4"
}

failed=0
while read -r name places; do
    first=${places%%:*}
    left=$(remote "$first" <<'REMOTE'
end=$(openssl x509 -in "/opt/dapier-host/secrets/$1/aws.crt" -noout -enddate | cut -d= -f2)
echo $((($(date -d "$end" +%s) - $(date +%s)) / 86400))
REMOTE
    )
    if [ "$left" -ge "$days" ] && [ "$force" != --force ]; then echo "$name: $left days left"; continue; fi
    openssl x509 -req -in "$ca/$name.csr" -CA "$ca/ca.pem" -CAkey "$ca/ca.key" -set_serial "0x$(openssl rand -hex 16 | sed 's/^./4/')" \
        -days 90 -sha256 -extfile "$ca/ext.cnf" -out "$work/$name.pem" 2>/dev/null
    openssl verify -CAfile "$ca/ca.pem" "$work/$name.pem" >/dev/null
    serial=$(openssl x509 -in "$work/$name.pem" -noout -serial | cut -d= -f2)
    accepted=1
    for place in $places; do install_one "$work/$name.pem" "${place%%:*}" "${place#*:}" "$serial" || { failed=1; accepted=0; break; }; done
    [ "$accepted" = 0 ] || cp "$work/$name.pem" "$ca/$name.pem"
done <<'PLACES'
api api:dapier-api
worker worker:dapier-worker worker-calls:dapier-worker-calls dropbox:dapier-dropbox
render render:dapier-render-worker
jobs jobs:dapier-jobs alarms:dapier-alarms
bridge bridge:dapier-bridge-events
PLACES
exit "$failed"
