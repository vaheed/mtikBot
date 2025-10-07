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
1. Populate environment variables in .env or GitHub Secrets:
   - TELEGRAM_TOKEN
   - DATABASE_URL
   - ROUTERS_JSON
   - FERNET_KEY
   - ADMIN_TELEGRAM_IDS
   - AUTO_PROVISION (true/false) — allow user self-service without admin approval
   - REMINDER_DAYS (e.g. 7,3,1) — days before expiry to DM users
2. Generate a Fernet key:
   ```
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
3. Ensure your MikroTik routers have REST API enabled (www-ssl) and reachable from the bot.

Security notes:
- Keep FERNET_KEY secret.
- Do not set MIKROTIK_VERIFY=false in production.

Run locally:
- Use docker-compose: `docker-compose up --build -d`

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
