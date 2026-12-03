"""
Centrální logger setup pro Gaming Content Agent.
Obsahuje sanitizaci citlivých údajů v logových zprávách (Fáze 1).
"""

import os
import re
import sys
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from dotenv import load_dotenv

_PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(_PROJECT_ROOT / ".env")

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# Vzory citlivých údajů k maskování
_SENSITIVE_PATTERNS = [
    # Anthropic API klíče
    (re.compile(r'sk-ant-[a-zA-Z0-9\-_]{10,}'), 'sk-ant-***'),
    # Telegram bot tokeny (např. v URL api.telegram.org/bot<token>/...)
    (re.compile(r'bot\d+:[A-Za-z0-9_-]{20,}'), 'bot***'),
    # Meta / Facebook / Threads Graph API tokeny
    (re.compile(r'\bEAA[A-Za-z0-9]{20,}'), 'EAA***'),
    # JSON / uvozovkový formát: "access_token": "...", "api_key": "..."
    (re.compile(r'(?i)(["\'])(api[_-]?key|access[_-]?token|password|token|secret|app[_-]?password|client[_-]?secret)\1\s*:\s*(["\'])[^"\']+\3'),
     lambda m: f'{m.group(1)}{m.group(2)}{m.group(1)}: {m.group(3)}***{m.group(3)}'),
    # WP Application Password s mezerami (4–6 skupin po 4 znacích, např. password=abcd efgh ijkl mnop)
    (re.compile(r'(?i)(password|app[_-]?password)\s*[=:]\s*(?:[A-Za-z0-9]{4}\s+){2,5}[A-Za-z0-9]{4}\b'),
     lambda m: f'{m.group(1)}=***'),
    # Obecné API klíče / tokeny v key=value formátu
    (re.compile(r'(?i)(api[_-]?key|access[_-]?token|password|token|secret|app[_-]?password|client[_-]?secret)\s*[=:]\s*["\']?[^\s"\',}]+["\']?'),
     lambda m: f'{m.group(1)}=***'),
    # Basic Auth header hodnoty
    (re.compile(r'Basic\s+[A-Za-z0-9+/=]{10,}'), 'Basic ***'),
    # Bearer token hodnoty (včetně Base64 znaků + / =)
    (re.compile(r'Bearer\s+[A-Za-z0-9\-_.+/=]{10,}'), 'Bearer ***'),
]


def _sanitize(text):
    """Zamaskuje citlivé údaje v textu podle _SENSITIVE_PATTERNS."""
    for pattern, replacement in _SENSITIVE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class SanitizingFormatter(logging.Formatter):
    """Formatter, který maskuje citlivé údaje ve VÝSLEDNÉM formátovaném stringu.

    Na rozdíl od filtru na record.msg/args tak pokryje i tracebacky
    z exc_info (URL s tokeny ve stack trace apod.).
    """

    def format(self, record):
        return _sanitize(super().format(record))


class SanitizingFilter(logging.Filter):
    """Filtr maskující msg/args (ponecháno pro zpětnou kompatibilitu).

    Nepokrývá text výjimek z exc_info — hlavní sanitizaci dělá
    SanitizingFormatter nad výsledným stringem.
    """

    def filter(self, record):
        if isinstance(record.msg, str):
            record.msg = self._sanitize(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self._sanitize(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    self._sanitize(a) if isinstance(a, str) else a
                    for a in record.args
                )
        return True

    @staticmethod
    def _sanitize(text):
        return _sanitize(text)


def setup_logger(name: str, log_file: str = None) -> logging.Logger:
    """
    Vrátí konfigurovaný logger s daným názvem.

    Formát: %(asctime)s [%(levelname)s] %(message)s
    Handler: StreamHandler (stdout) + volitelně RotatingFileHandler (5 MB × 5 záloh).
    Sanitizace: Automatické maskování API klíčů, hesel a tokenů.
    """
    logger = logging.getLogger(name)

    if logger.handlers:
        return logger

    level = getattr(logging, LOG_LEVEL, logging.INFO)
    logger.setLevel(level)

    formatter = SanitizingFormatter("%(asctime)s [%(levelname)s] %(message)s")

    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(level)
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    if log_file:
        try:
            log_path = Path(log_file)
            if not log_path.is_absolute():
                log_path = _PROJECT_ROOT / "logs" / log_path
            log_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                str(log_path), maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
            )
            file_handler.setLevel(level)
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
        except OSError:
            pass

    logger.propagate = False

    return logger
