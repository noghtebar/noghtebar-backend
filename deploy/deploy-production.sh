#!/usr/bin/env bash
set -euo pipefail
umask 077

root=/srv/noghtebar
repository_id=1485502396
registry=ghcr.io/noghtebar/noghtebar-backend
services=(backend web driver owner inspector)
delivery_workers=(realtime-worker push-worker)

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

read -r revision frontend_revision backend web driver owner inspector actor extra || fail 'Missing release manifest.'
IFS= read -r registry_token || fail 'Missing registry credential.'
[[ $revision =~ ^[0-9a-f]{40}$ && $frontend_revision =~ ^[0-9a-f]{40}$ && $actor =~ ^[A-Za-z0-9_-]+(\[bot\])?$ && -z $extra ]] ||
    fail 'Invalid release manifest.'
# GitHub credentials are opaque. Reject whitespace and controls without assuming a token format.
[[ -n $registry_token && ${#registry_token} -le 16384 && $registry_token != *[[:space:][:cntrl:]]* ]] ||
    fail 'Invalid registry credential.'
for service in "${services[@]}"; do
    [[ ${!service} =~ ^sha256:[0-9a-f]{64}$ ]] || fail "Invalid image digest for $service."
done

exec 9>"$root/deploy.lock"
flock -w 120 9
previous=$(realpath -e -- "$root/current")
[[ $previous == "$root/releases/"* && -f $previous/RELEASE_COMMIT ]]
release="$revision $frontend_revision"
if [[ $(<"$previous/RELEASE_COMMIT") == "$release" ]]; then
    echo "Production already runs backend $revision and frontend $frontend_revision."
    exit 0
fi

work=$(mktemp -d)
next=$(mktemp -d "$root/releases/$revision.${frontend_revision:0:12}.XXXXXXXX")
export DOCKER_CONFIG="$work/docker"
mkdir -m 700 -- "$DOCKER_CONFIG"
restart_started=false
activated=false

compose() {
    local directory=$1
    shift
    local files=(-f "$directory/compose.yaml" -f "$directory/compose.override.yaml")
    if [[ -f $directory/compose.images.yaml ]]; then
        files+=(-f "$directory/compose.images.yaml")
    fi
    docker compose --project-name noghtebar --project-directory "$directory" \
        --env-file "$directory/.env" "${files[@]}" "$@"
}

probe() {
    curl --fail --silent --show-error --max-time 8 \
        https://noghtebar.ir/api/health/ |
        python3 -c 'import json,sys; p=json.load(sys.stdin); sys.exit(p.get("status") != "ok" or p.get("service") != "alamut-api" or p.get("database") != "mysql")'
}

cleanup() {
    local status=$?
    trap - EXIT
    if [[ $activated == false && $(realpath -e -- "$root/current") != "$next" ]]; then
        if [[ $restart_started == true ]]; then
            echo 'Deployment failed. Reinstating the previous images.' >&2
            for worker in "${added_workers[@]}"; do
                if ! compose "$next" stop "$worker"; then
                    echo "Rollback needs attention. Could not stop $worker in $next." >&2
                    rm -rf -- "$work"
                    exit 1
                fi
            done
            if ! compose "$previous" up -d --wait --wait-timeout 180 \
                --no-build --pull never --no-deps "${rollback_services[@]}" || ! probe; then
                echo "Rollback needs attention. Previous release: $previous. Attempted release: $next." >&2
                rm -rf -- "$work"
                exit 1
            fi
        fi
        rm -rf -- "$next"
    fi
    rm -rf -- "$work"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

printf '%s\n' "$registry_token" | docker login ghcr.io -u "$actor" --password-stdin
unset registry_token
curl --fail --silent --show-error --location --retry 2 --max-time 120 \
    --proto '=https' --proto-redir '=https' \
    --output "$work/source.tar.gz" "https://api.github.com/repositories/$repository_id/tarball/$revision"
mkdir -- "$next/backend" "$next/infra"
tar -xzf "$work/source.tar.gz" --directory "$next/backend" --strip-components=1 --no-same-owner
install -m 644 -- "$next/backend/deploy/compose.yaml" "$next/compose.yaml"
install -m 644 -- "$next/backend/deploy/admin.nginx.conf" "$next/infra/admin.nginx.conf"
install -m 600 -- "$previous/.env" "$next/.env"
install -m 600 -- "$previous/compose.override.yaml" "$next/compose.override.yaml"
{
    printf 'services:\n'
    for service in "${services[@]}"; do
        printf '  %s:\n    image: %s/%s@%s\n' "$service" "$registry" "$service" "${!service}"
    done
    printf '  mail-worker:\n    image: %s/backend@%s\n' "$registry" "$backend"
    for worker in "${delivery_workers[@]}"; do
        if grep -Fxq "  $worker:" "$next/compose.yaml"; then
            printf '  %s:\n    image: %s/backend@%s\n' "$worker" "$registry" "$backend"
        fi
    done
} > "$next/compose.images.yaml"
printf '%s\n' "$release" > "$next/RELEASE_COMMIT"

compose "$next" config --quiet
compose "$next" pull "${services[@]}"

migration_checksums() {
    (cd -- "$1/backend" && find . -path '*/migrations/*.py' -type f -exec sha256sum {} + | LC_ALL=C sort)
}
migration_checksums "$previous" > "$work/previous-migrations"
migration_checksums "$next" > "$work/next-migrations"
if ! cmp -s -- "$work/previous-migrations" "$work/next-migrations"; then
    backup=$(mktemp "$root/backups/.before-$revision.XXXXXXXX")
    if ! compose "$previous" exec -T mysql sh -eu -c '
        export MYSQL_PWD="$MYSQL_PASSWORD"
        exec mysqldump --user="$MYSQL_USER" --single-transaction --quick \
            --no-tablespaces --set-gtid-purged=OFF "$MYSQL_DATABASE"
    ' | gzip -1 > "$backup"; then
        rm -f -- "$backup"
        echo 'The database backup failed. Production still uses the previous release.' >&2
        exit 1
    fi
    backup_name=${backup##*/}
    mv -T -- "$backup" "$root/backups/${backup_name#.}.sql.gz"
fi

restart_services=("${services[@]}")
rollback_services=("${services[@]}")
added_workers=()
for worker in "${delivery_workers[@]}"; do
    if grep -Fxq "  $worker:" "$next/compose.yaml"; then
        restart_services+=("$worker")
        if grep -Fxq "  $worker:" "$previous/compose.yaml"; then
            rollback_services+=("$worker")
        else
            added_workers+=("$worker")
        fi
    fi
done
if ! cmp -s -- "$previous/infra/admin.nginx.conf" "$next/infra/admin.nginx.conf"; then
    restart_services+=(admin)
    rollback_services+=(admin)
fi
restart_started=true
compose "$next" up -d --wait --wait-timeout 180 --no-build --pull never --no-deps "${restart_services[@]}"
probe
ln -s -- "$next" "$next/current-link"
mv -Tf -- "$next/current-link" "$root/current"
activated=true
echo "Production is healthy on backend $revision and frontend $frontend_revision."
