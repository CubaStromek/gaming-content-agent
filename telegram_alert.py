"""Alerty pro autopublish pipeline (Telegram + SMTP e-mail fallback).

Best-effort: alert nikdy nesmí shodit pipeline — všechny chyby se jen zalogují.
Pokud není Telegram nakonfigurován nebo selže (např. po zrušení starého bota),
automaticky se pokusí odeslat alert přes nakonfigurovaný SMTP e-mail.
"""
import html as html_module
import re
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests

import config
from logger import setup_logger

log = setup_logger(__name__)

_TAG_RE = re.compile(r'<[^>]+>')


def escape(text: str) -> str:
    """Escapuje uživatelský/externí text pro bezpečné vložení do HTML alertu."""
    return html_module.escape(str(text or ''), quote=False)


def _send_telegram(text: str) -> bool:
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return False
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": config.TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        if resp.status_code == 200:
            log.info("📲 Telegram alert odeslán")
            return True
        log.warning("Telegram alert selhal: HTTP %s %s", resp.status_code, resp.text[:200])
        return False
    except Exception as e:
        # Záměrně bez tracebacku — request URL obsahuje bot token.
        log.warning("Telegram alert selhal (síťová chyba): %s", type(e).__name__)
        return False


def _send_email_alert(text: str, subject: str = "GAMEfo Agent Alert") -> bool:
    if not (config.EMAIL_TO and config.SMTP_HOST and config.SMTP_USER and config.SMTP_PASSWORD):
        return False
    try:
        plain = html_module.unescape(_TAG_RE.sub('', text))
        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From'] = config.EMAIL_FROM or config.SMTP_USER
        msg['To'] = config.EMAIL_TO
        msg.attach(MIMEText(plain, 'plain', 'utf-8'))
        html_body = (
            '<!DOCTYPE html><html><body style="font-family:sans-serif;line-height:1.6;">'
            + text.replace('\n', '<br>\n')
            + '</body></html>'
        )
        msg.attach(MIMEText(html_body, 'html', 'utf-8'))

        ctx = ssl.create_default_context()
        if config.SMTP_PORT == 465:
            with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=15, context=ctx) as server:
                server.login(config.SMTP_USER, config.SMTP_PASSWORD)
                server.sendmail(msg['From'], [config.EMAIL_TO], msg.as_string())
        else:
            with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=15) as server:
                server.starttls(context=ctx)
                server.login(config.SMTP_USER, config.SMTP_PASSWORD)
                server.sendmail(msg['From'], [config.EMAIL_TO], msg.as_string())
        log.info("📧 E-mail alert odeslán na %s", config.EMAIL_TO)
        return True
    except Exception as e:
        log.warning("E-mail alert selhal: %s", type(e).__name__)
        return False


def send_alert(text: str, subject: str = "GAMEfo Agent Alert") -> bool:
    """Pošle alert přes Telegram; pokud není dostupný nebo selže, zkusí SMTP e-mail.

    Nikdy nevyhazuje výjimku — alert je doplňková funkce, ne kritická cesta.
    """
    if _send_telegram(text):
        return True
    if _send_email_alert(text, subject=subject):
        return True
    if not (config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID):
        log.warning("Alert neodeslán — chybí Telegram i SMTP konfigurace v .env")
    return False
