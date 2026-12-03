"""Article routes: /write-article, /write-article/output, /articles/<run_id>/<topic_index>."""

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Optional

from flask import Blueprint, request

from logger import setup_logger
from web.auth import require_auth, require_safe_origin
from web.helpers import json_response, safe_run_dir, get_json_dict
import web.helpers as state
from article_writer import parse_topics_from_report, scrape_full_article, write_article
from youtube_embed import prepare_short_news

log = setup_logger(__name__)

articles_bp = Blueprint('articles', __name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUTPUT_DIR = os.path.realpath(os.path.join(BASE_DIR, 'output'))
VALID_LENGTHS = frozenset({'short', 'medium', 'long'})


def _safe_run_dir(run_id: str) -> Optional[str]:
    """Vrátí absolutní cestu k run_dir nebo None, pokud by ušla z OUTPUT_DIR."""
    return safe_run_dir(run_id, OUTPUT_DIR)


def _save_article_result(run_dir, topic_index, result):
    # HTML čtou také podcasty a historie. Dashboard načítá jeden atomický
    # snímek, aby po přegenerování nekombinoval starý titulek s novým textem.
    prefix = Path(run_dir) / f'article_{topic_index}'
    for lang in ('cs', 'en'):
        path = prefix.with_name(f'{prefix.name}_{lang}.html')
        if result.get(lang):
            path.write_text(result[lang], encoding='utf-8')
        else:
            path.unlink(missing_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=run_dir, delete=False) as output:
            tmp_name = output.name
            json.dump(result, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp_name, prefix.with_suffix('.json'))
        tmp_name = None
    finally:
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)


@articles_bp.route('/write-article', methods=['POST'])
@require_safe_origin
@require_auth
def write_article_endpoint():
    data, err = get_json_dict(request)
    if err:
        return json_response({'error': err}), 400
    run_id = data.get('run_id', '')
    try:
        topic_index = int(data.get('topic_index', 0))
    except (TypeError, ValueError):
        return json_response({'error': 'topic_index must be an integer'}), 400
    article_length = data.get('length')
    if article_length is not None and article_length not in VALID_LENGTHS:
        return json_response({'error': 'Invalid length (expected short, medium, or long)'}), 400

    run_dir = _safe_run_dir(run_id)
    if run_dir is None:
        return json_response({'error': 'Invalid run_id'}), 400

    # Check-then-act v JEDNÉ lock sekci
    with state.article_writer_lock:
        if state.article_writer_state['running']:
            return json_response({'error': 'Already generating'}), 409
        state.article_writer_state = {
            'running': True,
            'result': None,
            'error': None,
        }

    def _release():
        with state.article_writer_lock:
            state.article_writer_state['running'] = False

    report_path = os.path.join(run_dir, 'report.txt')
    if not os.path.exists(report_path):
        _release()
        return json_response({'error': 'Report not found'}), 404

    try:
        with open(report_path, 'r', encoding='utf-8') as f:
            report_text = f.read()

        topics = parse_topics_from_report(report_text)
        if topic_index < 0 or topic_index >= len(topics):
            _release()
            return json_response({'error': 'Invalid topic_index'}), 400

        topic = topics[topic_index]
    except Exception:
        log.exception("Chyba při načítání report.txt pro run %s", run_id)
        _release()
        return json_response({'error': 'Failed to read report'}), 500

    def generate():
        try:
            source_texts = []
            video_ids = topic['source_video_ids'] = []
            for url in topic.get('sources', []):
                text = scrape_full_article(url, video_ids)
                if text and not text.startswith('[Chyba'):
                    source_texts.append(text)

            result = write_article(topic, source_texts, length=article_length)

            if 'error' in result:
                with state.article_writer_lock:
                    state.article_writer_state['running'] = False
                    state.article_writer_state['error'] = result['error']
                return

            if result.get('short_news'):
                prepare_short_news(result, topic)
            _save_article_result(run_dir, topic_index, result)

            with state.article_writer_lock:
                state.article_writer_state['running'] = False
                state.article_writer_state['result'] = result

        except Exception:
            log.exception("Generování článku selhalo (run_id=%s, topic=%d)", run_id, topic_index)
            with state.article_writer_lock:
                state.article_writer_state['running'] = False
                state.article_writer_state['error'] = 'Article generation failed (see server log)'

    thread = threading.Thread(target=generate, daemon=True)
    thread.start()

    return json_response({'status': 'started'})


@articles_bp.route('/write-article/output')
@require_auth
def write_article_output():
    with state.article_writer_lock:
        s = dict(state.article_writer_state)
    return json_response(s)


@articles_bp.route('/articles/<run_id>/<int:topic_index>')
@require_auth
def get_saved_article(run_id, topic_index):
    run_dir = _safe_run_dir(run_id)
    if run_dir is None:
        return json_response({'error': 'Invalid run_id'}), 400

    snapshot = Path(run_dir) / f'article_{topic_index}.json'
    if snapshot.is_file():
        try:
            return json_response(json.loads(snapshot.read_text(encoding='utf-8')))
        except (OSError, ValueError):
            log.warning("Poškozený snapshot %s — fallback na HTML", snapshot)

    # Historické výstupy před zavedením snímků obsahují jen jazykové HTML.
    result = {}
    for lang in ['cs', 'en']:
        filepath = os.path.join(run_dir, f'article_{topic_index}_{lang}.html')
        if os.path.exists(filepath):
            try:
                with open(filepath, 'r', encoding='utf-8') as f:
                    result[lang] = f.read()
            except OSError:
                continue

    if not result:
        return json_response({'error': 'Article not found'}), 404

    return json_response(result)
