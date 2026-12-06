# Noghtebar production deployment

`noghtebar-backend` runs Django CI and coordinates production releases. `noghtebar-frontend` runs type checks and builds the site and panels. A successful backend main CI run starts the release workflow. The scheduled job checks for frontend releases every fifteen minutes on GitHub Actions. If both main revisions match the last successful deployment, it skips the build and never connects to the server.

Enable these protections on the `main` branch of both repositories before inviting developers:

- Require a pull request, one approval, and a code owner review. Dismiss stale approvals when new commits are pushed and apply the rule to administrators.
- Require `Backend checks` in the backend repository and `Frontend checks` in the frontend repository once GitHub has recorded their first runs. Leave force pushes and branch deletion disabled.

## First release from the split repositories

1. Configure the backend repository's `production` environment to allow deployment from exactly `main`. Set `PRODUCTION_DEPLOY_KEY` and `PRODUCTION_KNOWN_HOSTS` for the server's restricted SSH command. Copy the existing public website build variables as applicable. Keep the repository variable `PRODUCTION_DEPLOY_ENABLED` unset until the server is ready.
2. Verify both CI runs and the current site health. Save a copy of the active `/usr/local/sbin/noghtebar-deploy` and verify the current release and backup. Disable the old repository's deployment workflow before updating the restricted command so it cannot send an old release manifest. Validate the new script with Bash and install it at the same path as root with mode `0755`.
3. Set `PRODUCTION_DEPLOY_ENABLED` to `true` and run **Deploy production** from backend `main`. This release uses the current database, volumes, environment file, and Compose project. Confirm that GitHub reports success, the recorded backend and frontend SHAs match both `main` branches, and the site and API return a healthy response.
4. If the first release fails, disable the backend deploy flag, restore the previous server command, and re-enable the old workflow. The deployment script attempts to restore the previous healthy application containers if activation fails. It never restores a database dump automatically.

## Realtime portal traffic

The Django image uses ASGI. Compose runs the realtime delivery and optional Web Push workers alongside the API. Install `deploy/nginx.conf` in the host Nginx HTTP configuration and validate it with `nginx -t` before reloading. The internal panel and admin proxies forward `/ws/v1/events/` to Django. After release, check a signed-in panel for live notifications and verify the site and API health endpoints.
