"""Sdílený stav a utility pro web blueprinty."""

from collections import deque
import json
import os
import re
import threading
from typing import Optional, Tuple

from flask import make_response


MAX_OUTPUT_LINES = 2000

# --- Agent state ---
agent_running = False
agent_thread = None
output_lines = deque(maxlen=MAX_OUTPUT_LINES)
output_base_index = 0
output_lock = threading.Lock()
articles_count = 0
sources_count = 0
run_success = False
sent_line_index = 0

# --- Article writer state ---
article_writer_state = {
    'running': False,
    'result': None,
    'error': None,
}
article_writer_lock = threading.Lock()

# --- Podcast writer state ---
podcast_writer_state = {
    'running': False,
    'result': None,
    'error': None,
}
podcast_writer_lock = threading.Lock()


def append_output_line(line: str) -> None:
    """Přidá řádek do kruhového bufferu output_lines (volat uvnitř output_lock)."""
    global output_base_index
    if len(output_lines) >= output_lines.maxlen:
        output_base_index += 1
    output_lines.append(line)


def json_response(data):
    """Vytvoří JSON response s UTF-8."""
    response = make_response(json.dumps(data, ensure_ascii=False))
    response.headers['Content-Type'] = 'application/json; charset=utf-8'
    return response


def safe_run_dir(run_id: str, output_dir: str) -> Optional[str]:
    """Vrátí absolutní cestu k podadresáři `run_id` v `output_dir`, nebo None při pokusu o únik."""
    if not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', run_id):
        return None
    real_base = os.path.realpath(output_dir)
    candidate = os.path.realpath(os.path.join(real_base, run_id))
    if candidate == real_base:
        return None
    try:
        if os.path.commonpath([candidate, real_base]) != real_base:
            return None
    except ValueError:
        return None
    return candidate


def get_json_dict(req) -> Tuple[Optional[dict], Optional[str]]:
    """Bezpečně parsuje JSON tělo requestu a vyžaduje JSON objekt (dict)."""
    try:
        data = req.get_json(force=True)
    except Exception:
        return None, 'Invalid JSON'
    if not isinstance(data, dict):
        return None, 'JSON body must be an object'
    return data, None
