"""Polling loop, state deduplication, and CLI for Star Cineplex ticket monitor."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import getpass
import json
import os
from pathlib import Path
import random
import sys
import time
from typing import Any

from .client import (
    AvailabilityResult,
    ShowInfo,
    StarCineplexError,
    check_ticket_availability,
    fetch_venues,
)
from .notifier import (
    AlertConfig,
    format_alert_message,
    notify_all,
    resolve_sms_provider,
    resolve_smtp_host,
)

DHAKA_TZ = timezone(timedelta(hours=6))


@dataclass
class AlertState:
    """Persistent alert deduplication state."""

    alerted_show_ids: set[str]
    alerted_on_sale_without_shows: bool = False

    @classmethod
    def load(cls, path: Path) -> "AlertState":
        if not path.exists():
            return cls(alerted_show_ids=set(), alerted_on_sale_without_shows=False)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                alerted_show_ids=set(raw.get("alerted_show_ids") or []),
                alerted_on_sale_without_shows=bool(raw.get("alerted_on_sale_without_shows", False)),
            )
        except Exception:
            return cls(alerted_show_ids=set(), alerted_on_sale_without_shows=False)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "alerted_show_ids": sorted(self.alerted_show_ids),
            "alerted_on_sale_without_shows": self.alerted_on_sale_without_shows,
            "updated_at": datetime.now(DHAKA_TZ).isoformat(),
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def determine_new_alerts(result: AvailabilityResult, state: AlertState) -> tuple[bool, list[ShowInfo]]:
    """Return (should_alert, new_shows) based on prior alerted state."""
    if result.active_shows:
        new_shows = [s for s in result.active_shows if s.show_id not in state.alerted_show_ids]
        return (len(new_shows) > 0), new_shows

    if result.is_listed_on_sale and not state.alerted_on_sale_without_shows:
        return True, []

    return False, []


def mark_alerted(result: AvailabilityResult, new_shows: list[ShowInfo], state: AlertState) -> None:
    """Update deduplication state after an alert is sent."""
    if new_shows:
        for s in new_shows:
            state.alerted_show_ids.add(s.show_id)
        state.alerted_on_sale_without_shows = True
    elif result.is_listed_on_sale:
        state.alerted_on_sale_without_shows = True


def _append_log(log_path: Path | None, text: str, is_error: bool = False) -> None:
    stream = sys.stderr if is_error else sys.stdout
    if stream is not None:
        print(text, file=stream, flush=True)
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.exists() and log_path.stat().st_size > 512 * 1024:
            # Keep only the most recent tail so multi-week background runs stay compact.
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-128 * 1024 :]
            log_path.write_text(tail, encoding="utf-8")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def _now_dhaka_str() -> str:
    return datetime.now(DHAKA_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def _load_file_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        return {}
    return json.loads(config_path.read_text(encoding="utf-8"))


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Monitor Star Cineplex (starcineplex.com) and alert immediately when tickets go on sale."
    )
    parser.add_argument(
        "--movie",
        default=None,
        help="Movie slug or title to watch (default: avengers-doomsday).",
    )
    parser.add_argument(
        "--branch",
        action="append",
        default=None,
        help="Optional branch name or slug filter (repeatable, e.g. --branch bashundhara --branch sks).",
    )
    parser.add_argument(
        "--date",
        action="append",
        default=None,
        help="Optional show date filter in YYYY-MM-DD (repeatable, e.g. --date 2026-12-19).",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Polling interval in seconds (default: 60).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single check and exit (code 0 if on sale, 2 if not yet, 1 on error).",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="Automatically open the Star Cineplex booking page in your browser when tickets go live.",
    )
    parser.add_argument("--no-toast", action="store_true", help="Disable Windows desktop toast notification.")
    parser.add_argument("--no-sound", action="store_true", help="Disable audible alarm sound.")
    parser.add_argument("--ntfy-topic", default=None, help="ntfy.sh topic name for instant phone push alerts.")
    parser.add_argument("--webhook-url", default=None, help="Discord or Slack webhook URL.")
    parser.add_argument("--telegram-token", default=None, help="Telegram bot token.")
    parser.add_argument("--telegram-chat-id", default=None, help="Telegram chat ID.")
    parser.add_argument("--email-to", default=None, help="Recipient email address(es), comma-separated.")
    parser.add_argument("--smtp-user", default=None, help="SMTP login email/username (e.g. your Gmail address).")
    parser.add_argument("--smtp-password", default=None, help="SMTP password or Gmail App Password.")
    parser.add_argument("--smtp-host", default=None, help="SMTP server host (auto-defaults for @gmail.com).")
    parser.add_argument("--smtp-port", type=int, default=None, help="SMTP port (default: 587; 465 for SSL).")
    parser.add_argument("--sms-to", default=None, help="Recipient mobile number(s) for SMS alerts.")
    parser.add_argument(
        "--sms-provider",
        choices=["twilio", "bulksmsbd", "textbelt", "custom"],
        default=None,
        help="SMS gateway provider.",
    )
    parser.add_argument("--config", default="config.json", help="Optional JSON config file path.")
    parser.add_argument("--state-file", default="state.json", help="Path to deduplication state JSON.")
    parser.add_argument(
        "--log-file",
        default=None,
        help="Optional path to append check/alert logs (recommended for background runs).",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Interactive setup wizard to configure Email & SMS alerts into config.json.",
    )
    parser.add_argument(
        "--reset-state",
        action="store_true",
        help="Clear previous alert state before checking.",
    )
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="Send a simulated alert right now to verify desktop/sound/SMS/email notifications.",
    )
    return parser


def _resolve_date_filters(args: argparse.Namespace) -> list[str]:
    file_cfg = _load_file_config(Path(args.config))
    if args.date is not None:
        return [d.strip() for d in args.date if d.strip()]
    env_dates = os.getenv("DATES", "")
    if env_dates.strip():
        return [d.strip() for d in env_dates.split(",") if d.strip()]
    return [str(d).strip() for d in (file_cfg.get("dates") or []) if str(d).strip()]


def _merge_config(args: argparse.Namespace) -> tuple[str, list[str], int, Path, AlertConfig]:
    file_cfg = _load_file_config(Path(args.config))

    movie = args.movie or os.getenv("MOVIE") or file_cfg.get("movie") or "avengers-doomsday"
    if args.branch is not None:
        branches = list(args.branch)
    elif os.getenv("BRANCHES"):
        branches = [b.strip() for b in os.getenv("BRANCHES", "").split(",") if b.strip()]
    else:
        branches = list(file_cfg.get("branches") or [])
    interval = int(args.interval if args.interval is not None else file_cfg.get("interval_seconds", 60))
    interval = max(15, interval)
    state_path = Path(args.state_file)

    cfg = AlertConfig(
        toast=not args.no_toast and bool(file_cfg.get("toast", True)),
        sound=not args.no_sound and bool(file_cfg.get("sound", True)),
        sound_repeats=int(file_cfg.get("sound_repeats", 3)),
        open_browser=bool(args.open_browser or file_cfg.get("open_browser", False)),
        ntfy_topic=(args.ntfy_topic or os.getenv("NTFY_TOPIC") or file_cfg.get("ntfy_topic") or "").strip(),
        ntfy_server=(os.getenv("NTFY_SERVER") or file_cfg.get("ntfy_server") or "https://ntfy.sh").strip(),
        telegram_bot_token=(
            args.telegram_token or os.getenv("TELEGRAM_BOT_TOKEN") or file_cfg.get("telegram_bot_token") or ""
        ).strip(),
        telegram_chat_id=(
            args.telegram_chat_id or os.getenv("TELEGRAM_CHAT_ID") or file_cfg.get("telegram_chat_id") or ""
        ).strip(),
        webhook_url=(args.webhook_url or os.getenv("WEBHOOK_URL") or file_cfg.get("webhook_url") or "").strip(),
        smtp_host=(args.smtp_host or os.getenv("SMTP_HOST") or file_cfg.get("smtp_host") or "").strip(),
        smtp_port=int(
            args.smtp_port
            if args.smtp_port is not None
            else (os.getenv("SMTP_PORT") or file_cfg.get("smtp_port") or 587)
        ),
        smtp_user=(args.smtp_user or os.getenv("SMTP_USER") or file_cfg.get("smtp_user") or "").strip(),
        smtp_password=(args.smtp_password or os.getenv("SMTP_PASSWORD") or file_cfg.get("smtp_password") or "").strip(),
        email_from=(os.getenv("EMAIL_FROM") or file_cfg.get("email_from") or "").strip(),
        email_to=(args.email_to or os.getenv("EMAIL_TO") or file_cfg.get("email_to") or "").strip(),
        sms_provider=(args.sms_provider or os.getenv("SMS_PROVIDER") or file_cfg.get("sms_provider") or "").strip(),
        sms_to=(args.sms_to or os.getenv("SMS_TO") or file_cfg.get("sms_to") or "").strip(),
        twilio_account_sid=(os.getenv("TWILIO_ACCOUNT_SID") or file_cfg.get("twilio_account_sid") or "").strip(),
        twilio_auth_token=(os.getenv("TWILIO_AUTH_TOKEN") or file_cfg.get("twilio_auth_token") or "").strip(),
        twilio_from=(os.getenv("TWILIO_FROM") or file_cfg.get("twilio_from") or "").strip(),
        bulksmsbd_api_key=(os.getenv("BULKSMSBD_API_KEY") or file_cfg.get("bulksmsbd_api_key") or "").strip(),
        bulksmsbd_sender_id=(os.getenv("BULKSMSBD_SENDER_ID") or file_cfg.get("bulksmsbd_sender_id") or "").strip(),
        textbelt_key=(os.getenv("TEXTBELT_KEY") or file_cfg.get("textbelt_key") or "").strip(),
        sms_api_url=(os.getenv("SMS_API_URL") or file_cfg.get("sms_api_url") or "").strip(),
        sms_api_method=(os.getenv("SMS_API_METHOD") or file_cfg.get("sms_api_method") or "POST").strip(),
        sms_api_headers=file_cfg.get("sms_api_headers") or {},
        sms_api_body=file_cfg.get("sms_api_body"),
    )
    return movie, list(branches), interval, state_path, cfg


def run_setup_wizard(config_path: Path) -> int:
    """Interactive CLI wizard to save Email and SMS settings to config.json."""
    existing = _load_file_config(config_path)
    print("=== Star Cineplex Ticket Alert Setup (Email & SMS) ===\n")

    data: dict[str, Any] = {
        "movie": existing.get("movie", "avengers-doomsday"),
        "branches": existing.get("branches", []),
        "interval_seconds": existing.get("interval_seconds", 60),
        "toast": existing.get("toast", True),
        "sound": existing.get("sound", True),
        "sound_repeats": existing.get("sound_repeats", 3),
        "open_browser": True,
    }

    # --- Email ---
    setup_email = input("Configure Email alerts? [Y/n]: ").strip().lower()
    if setup_email in ("", "y", "yes"):
        print("\nTip: For Gmail, turn on 2-Step Verification and create a 16-char App Password.")
        smtp_user = input(f"Sender email (SMTP user) [{existing.get('smtp_user', '')}]: ").strip() or existing.get("smtp_user", "")
        default_host = "smtp.gmail.com" if smtp_user.lower().endswith(("@gmail.com", "@googlemail.com")) else existing.get("smtp_host", "")
        smtp_host = input(f"SMTP host [{default_host}]: ").strip() or default_host
        smtp_port_str = input(f"SMTP port [{existing.get('smtp_port', 587)}]: ").strip()
        smtp_port = int(smtp_port_str) if smtp_port_str else int(existing.get("smtp_port", 587))
        smtp_password = getpass.getpass("SMTP / Gmail App Password (hidden, Enter to keep existing): ").strip() or existing.get("smtp_password", "")
        email_to = input(f"Alert recipient email(s) [{existing.get('email_to') or smtp_user}]: ").strip() or existing.get("email_to") or smtp_user
        data.update(
            {
                "smtp_host": smtp_host,
                "smtp_port": smtp_port,
                "smtp_user": smtp_user,
                "smtp_password": smtp_password,
                "email_to": email_to,
            }
        )

    # --- SMS ---
    setup_sms = input("\nConfigure SMS alerts? [Y/n]: ").strip().lower()
    if setup_sms in ("", "y", "yes"):
        print("Choose SMS provider:")
        print("  1) BulkSMSBD (Bangladesh)")
        print("  2) Twilio (Global / +880)")
        print("  3) Textbelt")
        print("  4) Custom HTTP / Android SMS Gateway URL")
        choice = input("Select 1-4 [1]: ").strip() or "1"
        sms_to = input(f"Your phone number (e.g. +88017XXXXXXXX) [{existing.get('sms_to', '')}]: ").strip() or existing.get("sms_to", "")
        data["sms_to"] = sms_to
        if choice == "1":
            data["sms_provider"] = "bulksmsbd"
            data["bulksmsbd_api_key"] = getpass.getpass("BulkSMSBD API key (hidden): ").strip() or existing.get("bulksmsbd_api_key", "")
            data["bulksmsbd_sender_id"] = input(f"BulkSMSBD Sender ID [{existing.get('bulksmsbd_sender_id', '')}]: ").strip() or existing.get("bulksmsbd_sender_id", "")
        elif choice == "2":
            data["sms_provider"] = "twilio"
            data["twilio_account_sid"] = input(f"Twilio Account SID [{existing.get('twilio_account_sid', '')}]: ").strip() or existing.get("twilio_account_sid", "")
            data["twilio_auth_token"] = getpass.getpass("Twilio Auth Token (hidden): ").strip() or existing.get("twilio_auth_token", "")
            data["twilio_from"] = input(f"Twilio From number (e.g. +1...) [{existing.get('twilio_from', '')}]: ").strip() or existing.get("twilio_from", "")
        elif choice == "3":
            data["sms_provider"] = "textbelt"
            data["textbelt_key"] = getpass.getpass("Textbelt API key (hidden): ").strip() or existing.get("textbelt_key", "")
        else:
            data["sms_provider"] = "custom"
            data["sms_api_url"] = input(f"SMS Gateway URL (can use {{to}} and {{message}}) [{existing.get('sms_api_url', '')}]: ").strip() or existing.get("sms_api_url", "")
            data["sms_api_method"] = (input(f"HTTP method (POST/GET) [{existing.get('sms_api_method', 'POST')}]: ").strip() or existing.get("sms_api_method", "POST")).upper()

    branches_raw = input("\nOptional branch filter (comma-separated, e.g. bashundhara,sks; Enter for all): ").strip()
    if branches_raw:
        data["branches"] = [b.strip() for b in branches_raw.split(",") if b.strip()]

    config_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"\nSaved configuration to {config_path}")

    gitignore = config_path.parent / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("config.json\nstate.json\n__pycache__/\n*.pyc\n", encoding="utf-8")

    test_now = input("Send a test alert now (desktop + Email + SMS)? [Y/n]: ").strip().lower()
    if test_now in ("", "y", "yes"):
        return main(["--config", str(config_path), "--test-alert"])
    return 0


def run_test_alert(cfg: AlertConfig, movie: str) -> int:
    """Trigger a simulated ticket-drop alert so the user can verify channels."""
    sample_show = ShowInfo(
        show_id="test-show-id",
        movie_id="644a3bb9-0dca-4b45-87b4-f86c90936dc5",
        venue_id="8be12859-1385-45b6-89da-46ab8154ea3d",
        venue_name="Bashundhara City Shopping Mall, Panthapath",
        venue_slug="bashundhara-city",
        date="2026-12-18",
        time="19:00",
        format="3D",
        language="en",
        status="Selling",
        available_seats=210,
        total_seats=248,
        online_seats=248,
        sales_channel="Both",
        min_price_bdt=550,
        max_price_bdt=650,
        seat_url="https://starcineplex.com/movies/avengers-doomsday",
    )
    fake_result = AvailabilityResult(
        movie_id=sample_show.movie_id,
        slug="avengers-doomsday",
        title=f"[TEST] {movie}",
        movie_url="https://starcineplex.com/movies/avengers-doomsday",
        release_date="2026-12-16",
        local_release_date="2026-12-18",
        bd_release_mode="on-sale",
        release_classification="Released",
        is_now_showing=True,
        is_listed_on_sale=True,
        active_shows=[sample_show],
        total_raw_shows=1,
    )
    print(f"[{_now_dhaka_str()}] Sending test alert...")
    statuses = notify_all(cfg, fake_result, [sample_show])
    print("Channel results:", json.dumps(statuses, indent=2))
    return 0


def run_check_once(
    movie: str,
    branches: list[str],
    state: AlertState,
    state_path: Path,
    cfg: AlertConfig,
    venues_cache: dict[str, dict[str, str]] | None = None,
    log_path: Path | None = None,
    dates: list[str] | None = None,
) -> AvailabilityResult:
    """Perform one live check and dispatch notifications if newly on sale."""
    result = check_ticket_availability(
        movie_query=movie,
        branch_filters=branches or None,
        venues_cache=venues_cache,
        date_filters=dates or None,
    )
    should_alert, new_shows = determine_new_alerts(result, state)

    if result.tickets_on_sale:
        if should_alert:
            title, body = format_alert_message(result, new_shows if new_shows else result.active_shows)
            _append_log(log_path, "\n" + "=" * 68)
            _append_log(log_path, f"[{_now_dhaka_str()}] {title}")
            _append_log(log_path, body)
            _append_log(log_path, "=" * 68)
            statuses = notify_all(cfg, result, new_shows)
            _append_log(log_path, f"Notification status: {statuses}")
            mark_alerted(result, new_shows, state)
            state.save(state_path)
        else:
            _append_log(
                log_path,
                f"[{_now_dhaka_str()}] ON SALE ({len(result.active_shows)} active show(s)) — already alerted. {result.movie_url}",
            )
    else:
        date_note = f", dates={','.join(dates)}" if dates else ""
        _append_log(
            log_path,
            f"[{_now_dhaka_str()}] Not selling yet | {result.title} "
            f"(mode={result.bd_release_mode}, localRelease={result.local_release_date}{date_note}, "
            f"activeShows=0/{result.total_raw_shows})",
        )
    return result


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.setup:
        return run_setup_wizard(Path(args.config))

    movie, branches, interval, state_path, cfg = _merge_config(args)
    dates = _resolve_date_filters(args)
    log_path = Path(args.log_file) if args.log_file else None

    if args.test_alert:
        return run_test_alert(cfg, movie)

    if args.reset_state and state_path.exists():
        state_path.unlink()

    state = AlertState.load(state_path)

    if args.once:
        try:
            result = run_check_once(movie, branches, state, state_path, cfg, log_path=log_path, dates=dates)
            return 0 if result.tickets_on_sale else 2
        except StarCineplexError as exc:
            _append_log(log_path, f"[{_now_dhaka_str()}] ERROR: {exc}", is_error=True)
            return 1

    email_enabled = bool(resolve_smtp_host(cfg) and cfg.email_to)
    sms_provider = resolve_sms_provider(cfg)
    sms_enabled = bool(sms_provider and cfg.sms_to)

    _append_log(log_path, f"Star Cineplex Ticket Monitor started at {_now_dhaka_str()}")
    _append_log(log_path, f"  Movie   : {movie}")
    _append_log(log_path, f"  Dates   : {', '.join(dates) if dates else 'All upcoming dates'}")
    _append_log(log_path, f"  Branches: {', '.join(branches) if branches else 'All branches'}")
    _append_log(log_path, f"  Interval: ~{interval}s (with slight jitter)")
    _append_log(
        log_path,
        f"  Alerts  : email={'yes' if email_enabled else 'no'}, "
        f"sms={f'yes ({sms_provider})' if sms_enabled else 'no'}, "
        f"toast={cfg.toast}, sound={cfg.sound}, browser={cfg.open_browser}, "
        f"ntfy={'yes' if cfg.ntfy_topic else 'no'}, "
        f"telegram={'yes' if (cfg.telegram_bot_token and cfg.telegram_chat_id) else 'no'}, "
        f"webhook={'yes' if cfg.webhook_url else 'no'}",
    )
    _append_log(log_path, "Press Ctrl+C to stop.\n")

    venues_cache: dict[str, dict[str, str]] | None = None
    consecutive_errors = 0

    try:
        while True:
            try:
                if venues_cache is None:
                    venues_cache = fetch_venues()
                run_check_once(
                    movie,
                    branches,
                    state,
                    state_path,
                    cfg,
                    venues_cache=venues_cache,
                    log_path=log_path,
                    dates=dates,
                )
                consecutive_errors = 0
                sleep_s = interval + random.uniform(-3.0, 5.0)
            except StarCineplexError as exc:
                consecutive_errors += 1
                backoff = min(300, interval * (2 ** min(consecutive_errors - 1, 3)))
                _append_log(
                    log_path,
                    f"[{_now_dhaka_str()}] Transient API error ({consecutive_errors}): {exc}. "
                    f"Retrying in {backoff:.0f}s...",
                    is_error=True,
                )
                sleep_s = backoff
            time.sleep(max(5.0, sleep_s))
    except KeyboardInterrupt:
        _append_log(log_path, "\nMonitor stopped.")
        return 0
