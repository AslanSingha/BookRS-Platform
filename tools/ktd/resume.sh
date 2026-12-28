#!/bin/bash
# BookRS: start a koha-testing-docker (ktd) container without redoing its
# setup when that setup has already been done (docs/koha-setup.md).
#
# ktd's run.sh provisions the instance on every container start, and that is
# not repeatable: on a second start koha-create stops at "User kohadev-koha
# already exists" and the container exits. So every restart meant a new
# container, and a new container rebuilds the Zebra index from every record
# (about 3 hours for 889,501 records).
#
# run.sh leaves /ktd_ready once a full setup has succeeded, and that file
# lives in the container's own filesystem, so it is still there on the next
# start. With it, only the services are started, on the existing index;
# without it (a new container), run.sh does the setup as before.
#
# Nothing here writes to Koha's database.

set -u

ROOT="${BOOKRS_KTD_ROOT:-}"            # a test runs this against a scratch root
INSTANCE="${KOHA_INSTANCE:-kohadev}"
READY="$ROOT/ktd_ready"

if [ ! -e "$READY" ]; then
    if id "$INSTANCE-koha" >/dev/null 2>&1; then
        # A setup was started here and never finished (the container was
        # stopped during it): run.sh would stop at koha-create again, and
        # Docker would restart it over and over. Say so, and wait.
        echo "[bookrs] An unfinished setup in this container: remove it (docker rm -f kohadev-koha-1)"
        echo "[bookrs] and run part 1 of docs/koha-setup.md again; the database is not touched."
        [ -n "${BOOKRS_KTD_WAIT:-}" ] && exec $BOOKRS_KTD_WAIT
        exec /bin/bash -c "trap : TERM INT; sleep infinity & wait"
    fi
    echo "[bookrs] No finished setup in this container: running ktd's run.sh"
    exec /bin/bash "$ROOT/kohadevbox/run.sh"
fi

echo "[bookrs] Setup already done in this container: starting the services only"
rm -f "$READY"

# Docker writes /etc/hosts and the hostname afresh on every start (run.sh
# sets them once).
echo "kohadevbox" > "$ROOT/etc/hostname"
hostname kohadevbox 2>/dev/null || true
OPAC_FQDN="${KOHA_OPAC_PREFIX:-}${INSTANCE}${KOHA_OPAC_SUFFIX:-}${KOHA_DOMAIN:-}"
INTRANET_FQDN="${KOHA_INTRANET_PREFIX:-}${INSTANCE}${KOHA_INTRANET_SUFFIX:-}${KOHA_DOMAIN:-}"
for line in "127.0.0.1 kohadevbox" "127.0.0.1    ${OPAC_FQDN} ${INTRANET_FQDN}"; do
    grep -Fxq "$line" "$ROOT/etc/hosts" 2>/dev/null || echo "$line" >> "$ROOT/etc/hosts"
done

while ! nc -z db 3306; do sleep 1; done

# A container stopped by a PC shutting down leaves its pid files behind, and
# a service that finds one may think it is already running.
rm -f "$ROOT/var/run/koha/$INSTANCE/"*.pid "$ROOT/var/run/apache2/apache2.pid" \
      "$ROOT/run/apache2/apache2.pid"

# Apache creates two error logs as root before anything else runs
# (docs/koha-setup.md, "Two log files come back owned by root").
chown -R "$INSTANCE-koha:$INSTANCE-koha" "$ROOT/var/log/koha/$INSTANCE"

service koha-common start              # Zebra, its indexer, Plack, workers, Z39.50
service apache2 start
service rabbitmq-server start || true  # as run.sh: Koha works without it

touch "$READY"
echo "[bookrs] koha-testing-docker resumed: no setup, no re-index"

[ -n "${BOOKRS_KTD_WAIT:-}" ] && exec $BOOKRS_KTD_WAIT    # a test ends here
exec /bin/bash -c "trap : TERM INT; sleep infinity & wait"
