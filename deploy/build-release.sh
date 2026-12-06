#!/usr/bin/env bash
set -euo pipefail

[[ $GITHUB_SHA =~ ^[0-9a-f]{40}$ && $FRONTEND_SHA =~ ^[0-9a-f]{40}$ ]]
registry=ghcr.io/noghtebar/noghtebar-backend
export DOCKER_CONFIG
DOCKER_CONFIG=$(mktemp -d)
trap 'rm -rf -- "$DOCKER_CONFIG"' EXIT
printf '%s\n' "$REGISTRY_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
unset REGISTRY_TOKEN

manifest="$GITHUB_SHA $FRONTEND_SHA"
build_image() {
    local service=$1 revision=$2 source=$3 digest
    shift 3
    docker buildx build --platform linux/amd64 --push \
        --tag "$registry/$service:$revision" \
        --label "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" \
        --label "org.opencontainers.image.revision=$revision" \
        --label "ir.noghtebar.source=$GITHUB_SERVER_URL/$source" \
        --metadata-file "$DOCKER_CONFIG/image.json" "$@"
    digest=$(jq -er '."containerimage.digest" | select(test("^sha256:[0-9a-f]{64}$"))' "$DOCKER_CONFIG/image.json")
    manifest+=" $digest"
}

build_image backend "$GITHUB_SHA" "$GITHUB_REPOSITORY" backend
build_image web "$FRONTEND_SHA" "$FRONTEND_REPOSITORY" \
    --build-arg SITE_URL=https://noghtebar.ir \
    --build-arg GOOGLE_SITE_VERIFICATION --build-arg BUSINESS_OPERATOR_NAME \
    --build-arg BUSINESS_CONTACT_EMAIL --build-arg BUSINESS_RETENTION_NOTICE \
    --build-arg BUSINESS_TERMS_NOTICE frontend
for panel in driver owner inspector; do
    build_image "$panel" "$FRONTEND_SHA" "$FRONTEND_REPOSITORY" --file frontend/Dockerfile.panel \
        --build-arg "PANEL=$panel" --build-arg SITE_URL=https://noghtebar.ir frontend
done

printf 'manifest=%s\n' "$manifest" >> "$GITHUB_OUTPUT"
