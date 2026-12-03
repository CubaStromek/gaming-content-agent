"""Core routes: /, /health, /start, /output, /status."""

import os
import re
import sys
import time
import subprocess
import threading

from flask import Blueprint, render_template, request

from logger import setup_logger
from web.auth import require_auth, require_safe_origin
from web.helpers import json_response, append_output_line
import web.helpers as state

log = setup_logger(__name__)

core_bp = Blueprint('core', __name__)

_start_time = time.time()
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_TIMEOUT_SECONDS = 1800  # 30 min pojistka

# Regex pro odstranění log prefixu: "2026-02-19 11:52:01,631 [INFO] " → ""
_LOG_PREFIX_RE = re.compile(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} \[(INFO|WARNING|ERROR|DEBUG)\]\s*')


def _strip_log_prefix(line: str) -> str:
    """Odstraní timestamp a log level prefix z řádku."""
    return _LOG_PREFIX_RE.sub('', line)


def run_agent_process():
    """Spustí main.py jako subprocess a zachytává výstup.

    Pozn.: rezervaci stavu (agent_running=True, vyčištění output_lines)
    provádí handler /start uvnitř locku — tady se stav jen průběžně plní
    a ve finally uvolňuje.
    """
    process = None
    try:
        env = os.environ.copy()
        env['PYTHONUNBUFFERED'] = '1'
        env['PYTHONIOENCODING'] = 'utf-8'

        process = subprocess.Popen(
            [sys.executable, '-u', os.path.join(BASE_DIR, 'main.py')],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=BASE_DIR,
            env=env,
        )
        deadline = time.monotonic() + AGENT_TIMEOUT_SECONDS

        for raw_line in process.stdout:
            if time.monotonic() > deadline:
                process.kill()
                with state.output_lock:
                    append_output_line(f"CHYBA: Agent prekrocil timeout ({AGENT_TIMEOUT_SECONDS}s) a byl ukoncen.")
                break

            line = raw_line.decode('utf-8', errors='replace').rstrip()
            if not line:
                continue

            clean_line = _strip_log_prefix(line)
            with state.output_lock:
                append_output_line(clean_line)

                if 'Analyzováno:' in line or 'Analyzovano:' in line:
                    try:
                        parts = line.replace('Analyzováno:', 'Analyzovano:').split('Analyzovano:')
                        state.articles_count = int(parts[1].split()[0])
                    except Exception:
                        pass
                elif 'Zdroje:' in line:
                    try:
                        state.sources_count = int(line.split('Zdroje:')[1].split()[0])
                    except Exception:
                        pass
                elif 'Nalezeno' in line and 'článků' in line:
                    try:
                        parts = line.split()
                        for i, part in enumerate(parts):
                            if part == 'Nalezeno':
                                state.articles_count = int(parts[i + 1])
                                break
                    except Exception:
                        pass

        process.wait(timeout=30)
        ok = (process.returncode == 0)

        with state.output_lock:
            state.run_success = ok
            if ok:
                append_output_line("=" * 70)
                append_output_line("HOTOVO! Agent dokoncil praci.")
                append_output_line("=" * 70)
            else:
                append_output_line(f"Agent skoncil s chybou (kod {process.returncode})")

    except Exception:
        log.exception("run_agent_process selhal")
        if process and process.poll() is None:
            try:
                process.kill()
            except Exception:
                pass
        with state.output_lock:
            state.run_success = False
            append_output_line("CHYBA: Beh agenta neocekavane selhal (viz server log).")
    finally:
        with state.output_lock:
            state.agent_running = False


@core_bp.route('/')
def index():
    return render_template('dashboard.html')


@core_bp.route('/health')
def healthcheck():
    return json_response({
        'status': 'ok',
        'uptime': round(time.time() - _start_time, 1),
        'version': '1.2',
    })


@core_bp.route('/start', methods=['POST'])
@require_safe_origin
@require_auth
def start():
    # Check-then-act v JEDNÉ lock sekci (včetně run_success a output_base_index)
    with state.output_lock:
        if state.agent_running:
            return json_response({'status': 'already_running'})
        state.agent_running = True
        state.output_lines.clear()
        state.output_base_index = 0
        state.articles_count = 0
        state.sources_count = 0
        state.sent_line_index = 0
        state.run_success = False

    state.agent_thread = threading.Thread(target=run_agent_process, daemon=True)
    state.agent_thread.start()

    return json_response({'status': 'started'})


@core_bp.route('/output')
@require_auth
def get_output():
    """Vrátí log řádky od daného offsetu (per-klient cursor přes ?since=N)."""
    since_param = request.args.get('since')
    with state.output_lock:
        base = state.output_base_index
        buf_len = len(state.output_lines)
        total = base + buf_len

        if since_param is not None:
            try:
                since = max(base, min(int(since_param), total))
            except ValueError:
                since = base
        else:
            since = max(base, min(state.sent_line_index, total))
            state.sent_line_index = total

        rel_start = since - base
        lines_list = list(state.output_lines)
        new_lines = lines_list[rel_start:]

        return json_response({
            'lines': new_lines,
            'cursor': total,
            'running': state.agent_running,
            'success': state.run_success,
            'articles': state.articles_count,
            'sources': state.sources_count,
        })


@core_bp.route('/status')
@require_auth
def status():
    with state.output_lock:
        running = state.agent_running
    return json_response({'running': running})
