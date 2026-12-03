"""Podcast routes: /generate-podcast, /generate-podcast/output, /podcast/<run_id>/<topic_index>/<lang>."""

import os
import threading

from flask import Blueprint, request

from logger import setup_logger
from web.auth import require_auth, require_safe_origin
from web.helpers import json_response, safe_run_dir, get_json_dict
import web.helpers as state
from article_writer import generate_podcast_script

log = setup_logger(__name__)

podcasts_bp = Blueprint('podcasts', __name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUTPUT_DIR = os.path.realpath(os.path.join(BASE_DIR, 'output'))


def _safe_run_dir(run_id: str):
    return safe_run_dir(run_id, OUTPUT_DIR)


@podcasts_bp.route('/generate-podcast', methods=['POST'])
@require_safe_origin
@require_auth
def generate_podcast_endpoint():
    data, err = get_json_dict(request)
    if err:
        return json_response({'error': err}), 400
    run_id = data.get('run_id', '')
    try:
        topic_index = int(data.get('topic_index', 0))
    except (TypeError, ValueError):
        return json_response({'error': 'topic_index must be an integer'}), 400
    lang = data.get('lang', 'cs')

    run_dir = _safe_run_dir(run_id)
    if run_dir is None:
        return json_response({'error': 'Invalid run_id'}), 400

    if lang not in ['cs', 'en']:
        return json_response({'error': 'Invalid lang'}), 400

    with state.podcast_writer_lock:
        if state.podcast_writer_state['running']:
            return json_response({'error': 'Already generating podcast'}), 409
        state.podcast_writer_state = {
            'running': True,
            'result': None,
            'error': None,
        }

    def _release():
        with state.podcast_writer_lock:
            state.podcast_writer_state['running'] = False

    article_path = os.path.join(run_dir, f'article_{topic_index}_{lang}.html')

    if not os.path.exists(article_path):
        _release()
        return json_response({'error': 'Article not found. Generate article first.'}), 404

    try:
        with open(article_path, 'r', encoding='utf-8') as f:
            article_html = f.read()
    except Exception:
        log.exception("Nelze přečíst článek pro podcast (%s)", article_path)
        _release()
        return json_response({'error': 'Failed to read article'}), 500

    def generate():
        try:
            result = generate_podcast_script(article_html, lang)

            if 'error' in result:
                with state.podcast_writer_lock:
                    state.podcast_writer_state['running'] = False
                    state.podcast_writer_state['error'] = result['error']
                return

            script_path = os.path.join(run_dir, f'podcast_{topic_index}_{lang}.txt')
            with open(script_path, 'w', encoding='utf-8') as f:
                f.write(result['script'])

            with state.podcast_writer_lock:
                state.podcast_writer_state['running'] = False
                state.podcast_writer_state['result'] = result

        except Exception:
            log.exception("Generování podcastu selhalo (run_id=%s, topic=%d)", run_id, topic_index)
            with state.podcast_writer_lock:
                state.podcast_writer_state['running'] = False
                state.podcast_writer_state['error'] = 'Podcast generation failed (see server log)'

    thread = threading.Thread(target=generate, daemon=True)
    thread.start()

    return json_response({'status': 'started'})


@podcasts_bp.route('/generate-podcast/output')
@require_auth
def generate_podcast_output():
    with state.podcast_writer_lock:
        s = dict(state.podcast_writer_state)
    return json_response(s)


@podcasts_bp.route('/podcast/<run_id>/<int:topic_index>/<lang>')
@require_auth
def get_saved_podcast(run_id, topic_index, lang):
    run_dir = _safe_run_dir(run_id)
    if run_dir is None:
        return json_response({'error': 'Invalid run_id'}), 400

    if lang not in ['cs', 'en']:
        return json_response({'error': 'Invalid lang'}), 400

    script_path = os.path.join(run_dir, f'podcast_{topic_index}_{lang}.txt')

    if not os.path.exists(script_path):
        return json_response({'error': 'Podcast script not found'}), 404

    with open(script_path, 'r', encoding='utf-8') as f:
        script = f.read()

    return json_response({'script': script})
