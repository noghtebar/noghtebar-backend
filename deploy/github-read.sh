#!/usr/bin/env bash

read_frontend_api() {
    local endpoint="repos/$FRONTEND_REPOSITORY/$1" payload
    # The backend token can read public data when GitHub permits it.
    if payload=$(gh api "$endpoint" 2>/dev/null); then
        printf "%s\n" "$payload"
        return
    fi
    echo "Authenticated read unavailable for $endpoint; retrying the public endpoint." >&2
    curl --fail --silent --show-error --retry 2 --retry-all-errors \
        --retry-max-time 35 --max-time 12 "https://api.github.com/$endpoint"
}
