# Star Cineplex Ticket Alert (`Avengers: Doomsday`)

Monitors Star Cineplex (`https://starcineplex.com/`) directly via its live catalog & showtime inventory APIs (`api.kichole.com`) and alerts you immediately via **SMS**, **Email**, desktop toast, sound, and browser auto-open when tickets go on sale.

## Option 1: 24/7 Cloud Monitoring (GitHub Actions — Runs Even When Your PC Is Off)

The included workflow [ticket-alert.yml](.github/workflows/ticket-alert.yml) checks Star Cineplex every ~5 minutes in the cloud and saves `.github-state.json` back to your repo so you are alerted once per showtime without spam.

1. Create a **private** GitHub repository and push this folder (`.gitignore` already excludes your local `config.json`, `state.json`, and `monitor.log`).
2. In your GitHub repo go to **Settings → Secrets and variables → Actions → New repository secret**, and add the secrets you want:
   - **Email:** `SMTP_USER` (e.g. `you@gmail.com`), `SMTP_PASSWORD` (16-char Gmail App Password), `EMAIL_TO` (optional: `SMTP_HOST`, `SMTP_PORT`).
   - **SMS (optional):** `SMS_PROVIDER` (`bulksmsbd` / `twilio` / `textbelt`), `SMS_TO`, plus the matching provider secrets (`BULKSMSBD_API_KEY`, or `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` / `TWILIO_FROM`, or `TEXTBELT_KEY`).
   - **Push (optional):** `NTFY_TOPIC` or `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`.
3. In GitHub → **Actions → Star Cineplex Ticket Alert → Run workflow**, you can set `test_alert = true` to verify your Email/SMS immediately from GitHub.

## Option 2: Local Windows Background Monitoring

Run the interactive setup wizard to save `config.json`:
```powershell
python monitor.py --setup
```
Test locally:
```powershell
python monitor.py --test-alert
```
Install/remove the silent Windows Task Scheduler check (every 2 minutes):
- Double-click `install_background_task.bat` to install & start
- Double-click `uninstall_background_task.bat` to stop & remove
- Check `monitor.log` to inspect recent checks
