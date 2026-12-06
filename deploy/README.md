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

## Live panel updates and Web Push

Install the updated `deploy/deploy-production.sh` as the restricted production command before releasing this version. Run the database migrations before starting the ASGI backend and the delivery workers. The split Compose configuration uses Redis for the channel layer. Apply the WebSocket location from `deploy/edge.nginx.conf` to the active edge Nginx configuration and validate it with `nginx -t` before reloading. The admin and panel images provide the upstream WebSocket proxy.

Django Admin staff with the monitoring capability can open **ارسال اعلان** and enter the recipient's exact username. The recipient can keep the notification menu open in a second browser. Confirm the menu and unread badge update without a reload. Verify a second account receives no update. Disable the sender's monitoring capability and confirm the form is denied.

Set `PUSH_PUBLIC_KEY`, `PUSH_PRIVATE_KEY` and a VAPID contact `PUSH_SUBJECT` such as `mailto:ops@example.com` to offer device notifications over HTTPS. Use a URL-safe Base64 uncompressed P-256 public point and a PEM path or Base64 DER private key supported by pywebpush. Keep the private key in the backend and worker configuration. Enable device notifications from the panel's notifications page. Test an owned device with the panel in the background and closed, then sign out and verify the subscription is gone. iOS Web Push requires an installed Home Screen web app on a supported release. The server accepts subscription URLs from FCM, Mozilla and Apple and rejects redirects.

For diagnosis, check the WebSocket upgrade status, the logs for `realtime-worker` and `push-worker`, and the count and oldest scheduled time of remaining rows in `logistics_realtimeevent` by kind. The WebSocket worker retries Redis delivery with backoff. The push worker retries transient failures up to ten attempts and removes expired provider subscriptions. The panels reconcile from REST after reconnect and periodically while visible. If the socket route is unavailable, the browser uses its shorter polling interval.


Open **عملیات حمل → گفت‌وگوی محموله** for a specific shipment. Switch between the owner and assigned driver in the conversation selector. Driver replacement revokes the previous driver's live subscription access and tells the old panel to refresh the conversation. Confirm reassignment using two distinct driver sessions. The same operations area supports live messages in an open ticket.

Routine notifications stay in the panel. Assignment changes and operational alerts can reach opted-in devices. An urgent manual notification or trip hold requests receipt confirmation and has a 30-minute follow-up deadline by default. Opening or reading the notice leaves the confirmation pending. Authorized monitoring staff can inspect overdue acknowledgements and queue ages in **وضعیت تحویل اعلان‌ها**. A delivered event delayed by at least five seconds is recorded in the worker logs. Measure user-visible delivery using browser acceptance checks through your edge.
