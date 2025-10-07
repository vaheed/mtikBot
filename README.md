# MikroTik VPN Telegram Bot — Clean Production Package

This package contains a clean production-ready Telegram bot to manage MikroTik PPP secrets via RouterOS REST API.

Included:
- app.py (bot with Persian/English localization and expiry worker)
- worker.py (separate expiry worker)
- Dockerfile
- docker-compose.yml
- requirements.txt
- .env.example
- tests/ (pytest)
- .github/workflows/ci.yml (GitHub Actions: run tests and build Docker image)

Before running:
1. Copy `.env.example` to `.env` and populate values:
   ```
   cp .env.example .env
   ```
   Required keys:
   - TELEGRAM_TOKEN
   - DATABASE_URL
   - ROUTERS_JSON or ROUTERS_JSON_FILE
   - ADMIN_TELEGRAM_IDS
   - AUTO_PROVISION (true/false) — allow user self-service without admin approval
   - REMINDER_DAYS (e.g. 7,3,1) — days before expiry to DM users
3. Ensure your MikroTik routers have REST API enabled (www-ssl) and reachable from the bot.

Security notes:
- Do not set MIKROTIK_VERIFY=false in production.

Run locally:
- Use docker-compose: `docker-compose up --build -d`

Routers configuration:
- Inline env example:
  ```env
  ROUTERS_JSON=[{"name":"r1","ip":"10.0.0.5:8443","user":"testuser","pass":"testpass"},{"name":"r2","ip":"10.0.0.6:10443","user":"testuser","pass":"testpass"}]
  ```
- File-based example (avoids JSON escaping issues):
  ```env
  ROUTERS_JSON_FILE=/app/routers.json
  ```
  And mount `routers.json` alongside the app (Docker) or place it in the path locally:
  ```json
  [
    {"name": "r1", "ip": "10.0.0.5:8443", "user": "testuser", "pass": "testpass"},
    {"name": "r2", "ip": "10.0.0.6:10443", "user": "testuser", "pass": "testpass"}
  ]
  ```
  The provided `docker-compose.yml` already mounts `./routers.json` to `/app/routers.json`.

GitHub Actions:
- CI runs tests and builds/pushes a Docker image to GitHub Container Registry (GHCR).
- Image name: `ghcr.io/<owner>/mtikbot` with tags: `latest`, branch, tag, and `sha`.
- Tests must pass before any image is built/pushed.

Admin features:
- Admin-only access controlled via `ADMIN_TELEGRAM_IDS` (comma-separated Telegram user IDs).
- Real-time admin notifications on: create, renew, suspend/unsuspend, delete, and auto-expire disables.
- Audit log stored in DB `events` table for all actions.
 - `/usage [username]` — show last 10 usage samples (admins can query any user).

Admin commands:
- `/report` — quick summary: totals, active, suspended, expired, expiring in 3 days.
- `/events` — last 10 actions from the audit log.

User self-service:
- Non-admin users see a menu to buy/create, renew, suspend/unsuspend (with approval), and view "my account".
- If `AUTO_PROVISION=true`, creation/renewal happens automatically on the first configured router.
- Users are auto-DM’d reminders on `REMINDER_DAYS` (7/3/1) with quick renew/pay buttons (payment placeholder for now).

Notes:
- Set `DISABLE_ON_EXPIRE=true` to automatically disable expired accounts on routers and notify admins.
- Keep `MIKROTIK_VERIFY=true` in production for TLS verification.
