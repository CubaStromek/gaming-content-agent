"""Decision Transparency API: /api/decisions/*.

Read-only endpointy pro dashboard, který ukazuje, jaká témata pipeline navrhla,
proč byla některá zahozena, náklady za LLM a zdraví RSS zdrojů.
"""

import json
import os
from typing import Optional

from flask import Blueprint, request

from web.auth import require_auth
from web.helpers import json_response, safe_run_dir

import feed_health
import feed_manager
import publish_log
from article_writer import parse_topics_from_report
from logger import setup_logger

log = setup_logger(__name__)

decisions_bp = Blueprint('decisions', __name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUTPUT_DIR = os.path.realpath(os.path.join(BASE_DIR, 'output'))


def _safe_run_dir(run_id: str) -> Optional[str]:
    return safe_run_dir(run_id, OUTPUT_DIR)


def _parse_int(name: str, default: int, min_val: int = 1, max_val: int = 365) -> int:
    raw = request.args.get(name)
    if raw is None:
        return default
    try:
        v = int(raw)
    except ValueError:
        return default
    return max(min_val, min(max_val, v))


@decisions_bp.route('/api/decisions/runs')
@require_auth
def api_recent_runs():
    """Posledních N běhů (distinct run_id) s agregáty."""
    limit = _parse_int('limit', 20, min_val=1, max_val=200)
    return json_response({'runs': publish_log.query_recent_runs(limit=limit)})


@decisions_bp.route('/api/decisions/run/<run_id>')
@require_auth
def api_decisions_for_run(run_id):
    """Detail jednoho běhu: log entries + parsed topics z report.txt."""
    run_dir = _safe_run_dir(run_id)
    if run_dir is None:
        return json_response({'error': 'Invalid run_id'}), 400

    decisions = publish_log.query_by_run(run_id)

    proposed_topics = []
    report_text = None
    report_path = os.path.join(run_dir, 'report.txt')
    if os.path.exists(report_path):
        try:
            with open(report_path, 'r', encoding='utf-8') as f:
                report_text = f.read()
            proposed_topics = parse_topics_from_report(report_text)
        except Exception:
            log.exception("Selhalo čtení report.txt pro run %s", run_id)

    articles_count = 0
    articles_path = os.path.join(run_dir, 'articles.json')
    if os.path.exists(articles_path):
        try:
            with open(articles_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                articles_count = data.get('total_articles', len(data.get('articles', [])))
        except Exception:
            log.exception("Selhalo čtení articles.json pro run %s", run_id)

    return json_response({
        'run_id': run_id,
        'decisions': decisions,
        'proposed_topics': proposed_topics,
        'report_text': report_text,
        'articles_count': articles_count,
    })


@decisions_bp.route('/api/decisions/timeline')
@require_auth
def api_timeline():
    """Per-day buckets za posledních N dní."""
    days = _parse_int('days', 14, min_val=1, max_val=90)
    return json_response({
        'days': days,
        'buckets': publish_log.query_timeline(days=days),
    })


@decisions_bp.route('/api/decisions/skip-reasons')
@require_auth
def api_skip_reasons():
    """Top skip reasons + příklady."""
    days = _parse_int('days', 30, min_val=1, max_val=180)
    limit = _parse_int('limit', 5, min_val=1, max_val=20)
    return json_response({
        'days': days,
        'reasons': publish_log.query_skip_reasons(days=days, limit=limit),
    })


@decisions_bp.route('/api/decisions/scoring')
@require_auth
def api_scoring():
    """Scatter datapoints virality × verdikt."""
    days = _parse_int('days', 30, min_val=1, max_val=180)
    return json_response({
        'days': days,
        'points': publish_log.query_scoring(days=days),
    })


@decisions_bp.route('/api/decisions/health-costs')
@require_auth
def api_health_costs():
    """Přehled nákladů (7d / 30d), nejčastěji blokovaných domén a zdraví RSS feedů."""
    try:
        costs_7d = publish_log.query_cost_summary(days=7)
        costs_30d = publish_log.query_cost_summary(days=30)
        failed_domains = publish_log.query_failed_source_domains(days=30, limit=8)
    except Exception:
        log.exception("Selhal dotaz na cost/failed_domains statistiky")
        costs_7d = {}
        costs_30d = {}
        failed_domains = []

    feeds_summary = {
        'total': 0,
        'enabled': 0,
        'disabled': 0,
        'auto_disabled': 0,
        'auto_disabled_list': [],
    }
    try:
        feeds = feed_manager.load_feeds()
        health_map = feed_health.get_all_health()
        feeds_summary['total'] = len(feeds)
        for f in feeds:
            if f.get('enabled', True):
                feeds_summary['enabled'] += 1
            else:
                feeds_summary['disabled'] += 1
            if f.get('auto_disabled'):
                feeds_summary['auto_disabled'] += 1
                h = health_map.get(f.get('name', ''), {})
                feeds_summary['auto_disabled_list'].append({
                    'id': f.get('id', ''),
                    'name': f.get('name', ''),
                    'url': f.get('url', ''),
                    'auto_disabled_at': f.get('auto_disabled_at', ''),
                    'consecutive_failures': h.get('consecutive_failures', 0),
                    'last_error': h.get('last_error', ''),
                })
    except Exception:
        log.exception("Selhalo načtení přehledu zdraví feedů")

    return json_response({
        'costs_7d': costs_7d,
        'costs_30d': costs_30d,
        'failed_domains_30d': failed_domains,
        'feeds': feeds_summary,
    })
