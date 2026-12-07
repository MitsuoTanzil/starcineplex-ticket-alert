"""Multi-channel notification dispatchers for ticket alerts."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from email.message import EmailMessage
from html import escape as html_escape, escape as xml_escape
import json
import os
import smtplib
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Any

from .client import AvailabilityResult, ShowInfo


@dataclass
class AlertConfig:
    """Configuration for alert delivery channels."""

    toast: bool = True
    sound: bool = True
    sound_repeats: int = 3
    open_browser: bool = False
    ntfy_topic: str = ""
    ntfy_server: str = "https://ntfy.sh"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    webhook_url: str = ""
    # Email (SMTP)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    email_from: str = ""
    email_to: str = ""
    # SMS
    sms_provider: str = ""
    sms_to: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from: str = ""
    bulksmsbd_api_key: str = ""
    bulksmsbd_sender_id: str = ""
    textbelt_key: str = ""
    sms_api_url: str = ""
    sms_api_method: str = "POST"
    sms_api_headers: dict[str, str] = field(default_factory=dict)
    sms_api_body: Any = None


def format_alert_message(result: AvailabilityResult, shows: list[ShowInfo], max_lines: int = 10) -> tuple[str, str]:
    """Build concise alert title and body text for notifications."""
    title = f"Tickets LIVE: {result.title} at Star Cineplex!"
    lines: list[str] = []
    if shows:
        lines.append(f"{len(shows)} show(s) currently selling:")
        for s in shows[:max_lines]:
            price_txt = ""
            if s.min_price_bdt and s.max_price_bdt:
                price_txt = (
                    f" | {s.min_price_bdt} BDT"
                    if s.min_price_bdt == s.max_price_bdt
                    else f" | {s.min_price_bdt}-{s.max_price_bdt} BDT"
                )
            lines.append(
                f"- {s.date} {s.time} | {s.venue_name} ({s.format}) | {s.available_seats} seats{price_txt}"
            )
        if len(shows) > max_lines:
            lines.append(f"...and {len(shows) - max_lines} more show(s).")
        lines.append(f"Book first show: {shows[0].seat_url}")
    else:
        lines.append("Movie moved to On Sale / Now Showing listing on Star Cineplex!")
    lines.append(f"Movie page: {result.movie_url}")
    return title, "\n".join(lines)


def _run_ps_encoded(ps_script: str, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def send_windows_toast(title: str, body: str) -> None:
    """Show a native Windows desktop notification (WinRT toast with NotifyIcon fallback)."""
    if sys.platform != "win32":
        return

    short_body = body if len(body) <= 240 else body[:237] + "..."
    toast_xml = (
        '<toast duration="long">'
        "<visual><binding template=\"ToastGeneric\">"
        f"<text>{xml_escape(title)}</text>"
        f"<text>{xml_escape(short_body)}</text>"
        "</binding></visual>"
        '<audio src="ms-winsoundevent:Notification.Looping.Alarm" loop="false"/>'
        "</toast>"
    )
    winrt_ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
        f"$xml.LoadXml(@'\n{toast_xml}\n'@)\n"
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)\n"
        "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'\n"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)\n"
    )
    try:
        _run_ps_encoded(winrt_ps, timeout=15)
        return
    except Exception:
        pass

    safe_title = title.replace("'", "''")
    safe_body = short_body.replace("'", "''")
    balloon_ps = (
        "Add-Type -AssemblyName System.Windows.Forms\n"
        "Add-Type -AssemblyName System.Drawing\n"
        "$notify = New-Object System.Windows.Forms.NotifyIcon\n"
        "$notify.Icon = [System.Drawing.SystemIcons]::Information\n"
        "$notify.Visible = $true\n"
        f"$notify.ShowBalloonTip(10000, '{safe_title}', '{safe_body}', [System.Windows.Forms.ToolTipIcon]::Info)\n"
        "Start-Sleep -Seconds 6\n"
        "$notify.Dispose()\n"
    )
    _run_ps_encoded(balloon_ps, timeout=20)


def play_alert_sound(repeats: int = 3) -> None:
    """Play an audible chime/beep sequence on Windows."""
    if sys.platform == "win32":
        import winsound

        pattern = [(880, 180), (1175, 180), (1568, 320)]
        for _ in range(max(1, repeats)):
            for freq, dur in pattern:
                winsound.Beep(freq, dur)
            time.sleep(0.15)
    else:
        print("\a", end="", flush=True)


def send_ntfy(topic: str, title: str, body: str, click_url: str, server: str = "https://ntfy.sh") -> None:
    """Send a push notification via ntfy.sh (or a custom ntfy server)."""
    base = server.rstrip("/")
    url = f"{base}/{urllib.parse.quote(topic.strip('/'))}"
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        method="POST",
        headers={
            "Title": title.encode("ascii", "ignore").decode("ascii") or "Star Cineplex Alert",
            "Priority": "urgent",
            "Tags": "ticket,rotating_light",
            "Click": click_url,
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"ntfy returned HTTP {resp.status}")


def send_telegram(bot_token: str, chat_id: str, message: str) -> None:
    """Send a Telegram message using Bot API."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": message,
            "disable_web_page_preview": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Telegram returned HTTP {resp.status}")


def send_webhook(webhook_url: str, title: str, body: str) -> None:
    """Send a JSON webhook compatible with Discord and Slack."""
    message = f"**{title}**\n{body}"
    payload = json.dumps({"content": message, "text": message}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "StarCineplexTicketAlert/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Webhook returned HTTP {resp.status}")


def format_sms_message(result: AvailabilityResult, shows: list[ShowInfo]) -> str:
    """Build a compact SMS-friendly alert message."""
    if shows:
        first = shows[0]
        extra = f" (+{len(shows) - 1} more)" if len(shows) > 1 else ""
        return (
            f"STAR CINEPLEX ALERT: {result.title} tickets are ON SALE! "
            f"{first.date} {first.time} at {first.venue_name} ({first.format}){extra}. "
            f"Book: {result.movie_url}"
        )
    return f"STAR CINEPLEX ALERT: {result.title} tickets are now ON SALE! Book: {result.movie_url}"


def _split_csv(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def resolve_smtp_host(cfg: AlertConfig) -> str:
    """Return configured SMTP host, defaulting to Gmail when smtp_user is a Gmail address."""
    if cfg.smtp_host:
        return cfg.smtp_host
    user_lower = cfg.smtp_user.lower()
    if user_lower.endswith("@gmail.com") or user_lower.endswith("@googlemail.com"):
        return "smtp.gmail.com"
    return ""


def send_email(cfg: AlertConfig, title: str, body: str, html_body: str | None = None) -> None:
    """Send an email alert via SMTP (SSL on port 465 or STARTTLS on other ports)."""
    host = resolve_smtp_host(cfg)
    if not host:
        raise ValueError("smtp_host is required (or use a @gmail.com smtp_user).")

    recipients = _split_csv(cfg.email_to)
    if not recipients:
        raise ValueError("email_to is required.")

    sender = cfg.email_from or cfg.smtp_user
    if not sender:
        raise ValueError("email_from or smtp_user is required.")

    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    if cfg.smtp_port == 465:
        with smtplib.SMTP_SSL(host, cfg.smtp_port, timeout=20, context=context) as server:
            if cfg.smtp_user and cfg.smtp_password:
                server.login(cfg.smtp_user, cfg.smtp_password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, cfg.smtp_port, timeout=20) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            if cfg.smtp_user and cfg.smtp_password:
                server.login(cfg.smtp_user, cfg.smtp_password)
            server.send_message(msg)


def _format_html_email(title: str, result: AvailabilityResult, shows: list[ShowInfo]) -> str:
    rows = ""
    for s in shows[:15]:
        price_txt = ""
        if s.min_price_bdt and s.max_price_bdt:
            price_txt = (
                f"{s.min_price_bdt} BDT"
                if s.min_price_bdt == s.max_price_bdt
                else f"{s.min_price_bdt}-{s.max_price_bdt} BDT"
            )
        rows += (
            "<tr>"
            f"<td style='padding:6px 10px;border:1px solid #ddd'>{html_escape(s.date)} {html_escape(s.time)}</td>"
            f"<td style='padding:6px 10px;border:1px solid #ddd'>{html_escape(s.venue_name)}</td>"
            f"<td style='padding:6px 10px;border:1px solid #ddd'>{html_escape(s.format)}</td>"
            f"<td style='padding:6px 10px;border:1px solid #ddd'>{s.available_seats}</td>"
            f"<td style='padding:6px 10px;border:1px solid #ddd'>{html_escape(price_txt)}</td>"
            f"<td style='padding:6px 10px;border:1px solid #ddd'><a href='{html_escape(s.seat_url)}'>Select Seats</a></td>"
            "</tr>"
        )
    table_html = (
        "<table style='border-collapse:collapse;font-family:sans-serif;font-size:14px'>"
        "<thead><tr>"
        "<th style='padding:6px 10px;border:1px solid #ddd;text-align:left'>Showtime</th>"
        "<th style='padding:6px 10px;border:1px solid #ddd;text-align:left'>Branch</th>"
        "<th style='padding:6px 10px;border:1px solid #ddd;text-align:left'>Format</th>"
        "<th style='padding:6px 10px;border:1px solid #ddd;text-align:left'>Seats</th>"
        "<th style='padding:6px 10px;border:1px solid #ddd;text-align:left'>Price</th>"
        "<th style='padding:6px 10px;border:1px solid #ddd;text-align:left'>Book</th>"
        "</tr></thead>"
        f"<tbody>{rows}</tbody></table>"
        if shows
        else "<p>The movie moved to Star Cineplex's On Sale / Now Showing listing.</p>"
    )
    return (
        "<html><body style='font-family:sans-serif'>"
        f"<h2>{html_escape(title)}</h2>"
        f"{table_html}"
        f"<p style='margin-top:16px'><a href='{html_escape(result.movie_url)}'>Open {html_escape(result.title)} on Star Cineplex</a></p>"
        "</body></html>"
    )


def resolve_sms_provider(cfg: AlertConfig) -> str:
    """Determine which SMS provider is configured."""
    explicit = cfg.sms_provider.strip().lower()
    if explicit:
        return explicit
    if cfg.twilio_account_sid and cfg.twilio_auth_token and cfg.twilio_from:
        return "twilio"
    if cfg.bulksmsbd_api_key:
        return "bulksmsbd"
    if cfg.textbelt_key:
        return "textbelt"
    if cfg.sms_api_url:
        return "custom"
    return ""


def _normalize_bd_number(phone: str) -> str:
    cleaned = "".join(ch for ch in phone.strip() if ch.isdigit() or ch == "+")
    if cleaned.startswith("+"):
        cleaned = cleaned[1:]
    if cleaned.startswith("01") and len(cleaned) == 11:
        return "88" + cleaned
    return cleaned


def _render_template(value: Any, vars_map: dict[str, str]) -> Any:
    if isinstance(value, str):
        rendered = value
        for k, v in vars_map.items():
            rendered = rendered.replace("{" + k + "}", v)
        return rendered
    if isinstance(value, dict):
        return {k: _render_template(v, vars_map) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_template(v, vars_map) for v in value]
    return value


def send_sms_twilio(cfg: AlertConfig, to_number: str, message: str) -> None:
    """Send an SMS via Twilio REST API."""
    url = f"https://api.twilio.com/2010-04-01/Accounts/{urllib.parse.quote(cfg.twilio_account_sid)}/Messages.json"
    auth = base64.b64encode(f"{cfg.twilio_account_sid}:{cfg.twilio_auth_token}".encode("utf-8")).decode("ascii")
    form = urllib.parse.urlencode(
        {"From": cfg.twilio_from, "To": to_number, "Body": message}
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=form,
        method="POST",
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Twilio returned HTTP {resp.status}")


def send_sms_bulksmsbd(cfg: AlertConfig, to_number: str, message: str) -> None:
    """Send an SMS via BulkSMSBD REST API (Bangladesh)."""
    form_data: dict[str, str] = {
        "api_key": cfg.bulksmsbd_api_key,
        "type": "text",
        "number": _normalize_bd_number(to_number),
        "message": message,
    }
    if cfg.bulksmsbd_sender_id:
        form_data["senderid"] = cfg.bulksmsbd_sender_id

    req = urllib.request.Request(
        "https://bulksmsbd.net/api/smsapi",
        data=urllib.parse.urlencode(form_data).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status >= 400:
            raise RuntimeError(f"BulkSMSBD returned HTTP {resp.status}: {raw}")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return
        code = parsed.get("response_code")
        if code is not None and int(code) != 202:
            raise RuntimeError(f"BulkSMSBD error {code}: {parsed.get('error_message') or raw}")


def send_sms_textbelt(cfg: AlertConfig, to_number: str, message: str) -> None:
    """Send an SMS via Textbelt REST API."""
    payload = json.dumps(
        {"phone": to_number, "message": message, "key": cfg.textbelt_key}
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://textbelt.com/text",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        parsed = json.loads(resp.read().decode("utf-8"))
        if not parsed.get("success"):
            raise RuntimeError(f"Textbelt error: {parsed.get('error') or parsed}")


def send_sms_custom(cfg: AlertConfig, to_number: str, title: str, message: str) -> None:
    """Send an SMS via a user-configured HTTP/HTTPS SMS gateway endpoint."""
    vars_map = {
        "to": to_number,
        "message": message,
        "title": title,
        "to_url": urllib.parse.quote(to_number),
        "message_url": urllib.parse.quote(message),
    }
    url = _render_template(cfg.sms_api_url, vars_map)
    method = (cfg.sms_api_method or "POST").upper()
    headers = {"User-Agent": "StarCineplexTicketAlert/1.0"}
    headers.update(_render_template(cfg.sms_api_headers or {}, vars_map))

    data: bytes | None = None
    if method != "GET":
        body_tpl = cfg.sms_api_body if cfg.sms_api_body is not None else {"to": "{to}", "message": "{message}"}
        rendered_body = _render_template(body_tpl, vars_map)
        if isinstance(rendered_body, (dict, list)):
            headers.setdefault("Content-Type", "application/json")
            data = json.dumps(rendered_body).encode("utf-8")
        else:
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
            data = str(rendered_body).encode("utf-8")

    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Custom SMS endpoint returned HTTP {resp.status}")


def send_sms(cfg: AlertConfig, title: str, message: str) -> None:
    """Dispatch SMS alerts to one or more recipients using the configured provider."""
    provider = resolve_sms_provider(cfg)
    if not provider:
        raise ValueError("No SMS provider configured.")
    recipients = _split_csv(cfg.sms_to)
    if not recipients:
        raise ValueError("sms_to phone number is required.")

    for number in recipients:
        if provider == "twilio":
            send_sms_twilio(cfg, number, message)
        elif provider == "bulksmsbd":
            send_sms_bulksmsbd(cfg, number, message)
        elif provider == "textbelt":
            send_sms_textbelt(cfg, number, message)
        elif provider == "custom":
            send_sms_custom(cfg, number, title, message)
        else:
            raise ValueError(f"Unsupported sms_provider '{provider}'.")


def notify_all(cfg: AlertConfig, result: AvailabilityResult, new_shows: list[ShowInfo]) -> dict[str, str]:
    """Dispatch alerts across all enabled channels; returns per-channel status."""
    shows_for_msg = new_shows if new_shows else result.active_shows
    title, body = format_alert_message(result, shows_for_msg)
    target_url = shows_for_msg[0].seat_url if shows_for_msg else result.movie_url
    statuses: dict[str, str] = {}

    if cfg.toast:
        try:
            send_windows_toast(title, body)
            statuses["toast"] = "sent"
        except Exception as exc:
            statuses["toast"] = f"error: {exc}"

    if cfg.ntfy_topic:
        try:
            send_ntfy(cfg.ntfy_topic, title, body, target_url, server=cfg.ntfy_server)
            statuses["ntfy"] = "sent"
        except Exception as exc:
            statuses["ntfy"] = f"error: {exc}"

    if cfg.telegram_bot_token and cfg.telegram_chat_id:
        try:
            send_telegram(cfg.telegram_bot_token, cfg.telegram_chat_id, f"{title}\n\n{body}")
            statuses["telegram"] = "sent"
        except Exception as exc:
            statuses["telegram"] = f"error: {exc}"

    if cfg.webhook_url:
        try:
            send_webhook(cfg.webhook_url, title, body)
            statuses["webhook"] = "sent"
        except Exception as exc:
            statuses["webhook"] = f"error: {exc}"

    if resolve_smtp_host(cfg) and cfg.email_to:
        try:
            html_body = _format_html_email(title, result, shows_for_msg)
            send_email(cfg, title, body, html_body=html_body)
            statuses["email"] = "sent"
        except Exception as exc:
            statuses["email"] = f"error: {exc}"

    sms_provider = resolve_sms_provider(cfg)
    if sms_provider and cfg.sms_to:
        try:
            sms_text = format_sms_message(result, shows_for_msg)
            send_sms(cfg, title, sms_text)
            statuses["sms"] = f"sent ({sms_provider})"
        except Exception as exc:
            statuses["sms"] = f"error: {exc}"

    if cfg.open_browser:
        try:
            webbrowser.open(target_url)
            statuses["browser"] = f"opened {target_url}"
        except Exception as exc:
            statuses["browser"] = f"error: {exc}"

    if cfg.sound:
        try:
            play_alert_sound(repeats=cfg.sound_repeats)
            statuses["sound"] = "played"
        except Exception as exc:
            statuses["sound"] = f"error: {exc}"

    return statuses
