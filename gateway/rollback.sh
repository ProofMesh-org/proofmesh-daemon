#!/bin/bash
set -eu
cd /opt/proofmesh-edge
test "$(hostname)" = proofmesh-staging-01
sha256sum --quiet -c rollback.sha256
nginx -t
cp -a rollback/renew /etc/letsencrypt/renewal-hooks/deploy/proofmesh
cp -a rollback/receive.py /opt/proofmesh-staging/receive.py
docker compose stop public </dev/null
systemctl enable --now nginx
f=/etc/systemd/system/pmev-private-l1.service.d/edge.conf
if test -f "$f";then
 systemctl stop pmev-private-l1
 mv "$f" rollback/edge-removed.conf
 systemctl daemon-reload
 systemctl start pmev-private-l1
fi
