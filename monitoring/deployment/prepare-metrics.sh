#!/bin/bash
# Prepare a new release only; never activate services or overwrite existing credentials.
set -euo pipefail
umask 077
[[ $# == 2 ]] || { echo 'usage: prepare-metrics.sh TRUSTED_ARCHIVE SHA256'; exit 2; }
[[ $EUID == 0 ]] || { echo 'root required'; exit 2; }
archive=$(realpath "$1"); digest=$2
[[ $digest =~ ^[a-f0-9]{64}$ ]] || exit 2
[[ $(sha256sum "$archive" | cut -d' ' -f1) == "$digest" ]] || { echo 'archive digest mismatch'; exit 1; }
[[ $(dpkg-query -W -f='${Version}' gunicorn) == 25.1.0-1 ]] || { echo 'unreviewed gunicorn version'; exit 1; }
id herdrmetrics >/dev/null; getent group herdr-quota-read >/dev/null
[[ ! -e /opt/herdr-metrics/current ]] || { echo 'existing release: refusing overwrite'; exit 1; }
for f in tls-key.pem tls-cert.pem token-sha256 ca.pem prometheus.token; do [[ ! -e /etc/herdr-metrics/$f ]] || exit 1; done
work=$(mktemp -d /var/tmp/herdr-metrics.XXXXXX)
trap 'rm -rf -- "$work"' EXIT
# Extract only regular files from a trusted, digest-pinned git archive.
python3 - "$archive" "$work" <<'PY'
import tarfile,sys,pathlib
with tarfile.open(sys.argv[1]) as t:
    members=[m for m in t.getmembers() if m.name.split('/')[0] in ('monitoring','agent_platform_dashboard')]
    for m in members:
        p=pathlib.PurePosixPath(m.name)
        if p.is_absolute() or '..' in p.parts or not (m.isfile() or m.isdir()): raise ValueError('unsafe archive member')
    t.extractall(sys.argv[2],members=members,filter='data')
PY
openssl req -x509 -newkey rsa:3072 -nodes -days 365 -subj /CN=Herdr-Metrics-CA -addext basicConstraints=critical,CA:TRUE -keyout "$work/ca.key" -out "$work/ca.pem" 2>/dev/null
openssl req -new -newkey rsa:2048 -nodes -subj /CN=10.77.0.1 -keyout "$work/tls-key.pem" -out "$work/server.csr" 2>/dev/null
printf 'subjectAltName=IP:10.77.0.1\nextendedKeyUsage=serverAuth\nbasicConstraints=critical,CA:FALSE\n' > "$work/extensions"
openssl x509 -req -in "$work/server.csr" -CA "$work/ca.pem" -CAkey "$work/ca.key" -CAcreateserial -days 90 -extfile "$work/extensions" -out "$work/tls-cert.pem" 2>/dev/null
openssl verify -CAfile "$work/ca.pem" -verify_ip 10.77.0.1 "$work/tls-cert.pem"
openssl rand -hex 32 | tr -d '\n' > "$work/prometheus.token"
sha256sum "$work/prometheus.token" | cut -d' ' -f1 > "$work/token-sha256"
install -d -m 0755 /opt/herdr-metrics/current
cp -a "$work/monitoring" "$work/agent_platform_dashboard" /opt/herdr-metrics/current/
chown -R root:root /opt/herdr-metrics/current
chmod -R a+rX,go-w /opt/herdr-metrics/current
install -d -m 0700 /etc/herdr-metrics
for f in tls-key.pem tls-cert.pem token-sha256 ca.pem prometheus.token; do install -m 0600 "$work/$f" /etc/herdr-metrics/; done
# CA private key is deliberately not retained; rotation requires a new trust bundle.
echo 'Prepared only. No units installed or activated. Transfer CA and token via authorized secure channel before admission.'
