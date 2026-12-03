"""Feed Management API: /api/feeds/*."""

import re

from flask import Blueprint, request

from logger import setup_logger
from web.auth import require_auth, require_safe_origin
from web.helpers import json_response, get_json_dict
import feed_health
import feed_manager
import net_safety

log = setup_logger(__name__)

_FEED_MAX_BYTES = 5 * 1024 * 1024  # 5 MB
_FEED_TIMEOUT = 10  # s
_FEED_MAX_REDIRECTS = 3


def _is_safe_feed_url(url: str) -> bool:
    """SSRF pravidlo: jen http(s) a veřejné routovatelné IP (vč. blokování CGNAT 100.64.0.0/10)."""
    return net_safety.is_safe_external_url(url, allow_http=True)


def _fetch_and_parse_feed(url: str):
    """Bezpečně stáhne RSS (SSRF + redirecty + 5 MB limit) a zvaliduje feedparserem.

    Vrací (ok: bool, info_dict_or_error_str).
    """
    import feedparser as fp

    if not url or not re.match(r'^https?://', url):
        return False, 'Invalid URL'

    data, _ctype, _final_url, err = net_safety.stream_download(
        url,
        max_bytes=_FEED_MAX_BYTES,
        timeout=_FEED_TIMEOUT,
        max_redirects=_FEED_MAX_REDIRECTS,
        allow_http=True,
        headers={'User-Agent': 'GAMEfo-FeedCheck/1.0 (+https://gamefo.cz)'},
    )
    if err:
        return False, err

    try:
        result = fp.parse(data)
        if result.bozo and not result.entries:
            return False, 'Not a valid RSS feed'
        return True, {
            'title': result.feed.get('title', ''),
            'entries': len(result.entries),
        }
    except Exception:
        log.exception("feedparser selhal pro %s", url[:80])
        return False, 'Failed to parse RSS feed'


feeds_api_bp = Blueprint('feeds_api', __name__)


@feeds_api_bp.route('/api/feeds', methods=['GET'])
@require_auth
def api_get_feeds():
    feeds = feed_manager.load_feeds()
    try:
        health_map = feed_health.get_all_health()
    except Exception:
        health_map = {}

    enriched = []
    for f in feeds:
        item = dict(f)
        h = health_map.get(f.get('name', ''))
        if h:
            item['health'] = {
                'consecutive_failures': h.get('consecutive_failures', 0),
                'last_success': h.get('last_success'),
                'last_failure': h.get('last_failure'),
                'last_error': h.get('last_error', ''),
            }
        enriched.append(item)
    return json_response({'feeds': enriched})


@feeds_api_bp.route('/api/feeds', methods=['POST'])
@require_safe_origin
@require_auth
def api_add_feed():
    data, err = get_json_dict(request)
    if err:
        return json_response({'error': err}), 400
    name = data.get('name', '')
    url = data.get('url', '')
    lang = data.get('lang', 'en')

    if not isinstance(url, str) or not re.match(r'^https?://', url):
        return json_response({'error': 'Invalid URL'}), 400
    if not _is_safe_feed_url(url):
        return json_response({'error': 'URL must resolve to a public address'}), 400

    feed, error = feed_manager.add_feed(name, url, lang)
    if error:
        return json_response({'error': error}), 400

    return json_response({'feed': feed})


@feeds_api_bp.route('/api/feeds/<feed_id>', methods=['PUT'])
@require_safe_origin
@require_auth
def api_update_feed(feed_id):
    data, err = get_json_dict(request)
    if err:
        return json_response({'error': err}), 400
    kwargs = {}
    for key in ('name', 'url', 'lang', 'enabled'):
        if key in data:
            kwargs[key] = data[key]

    if 'url' in kwargs:
        new_url = kwargs['url']
        if not isinstance(new_url, str) or not re.match(r'^https?://', new_url):
            return json_response({'error': 'Invalid URL'}), 400
        if not _is_safe_feed_url(new_url):
            return json_response({'error': 'URL must resolve to a public address'}), 400

    feed, error = feed_manager.update_feed(feed_id, **kwargs)
    if error:
        return json_response({'error': error}), 400

    return json_response({'feed': feed})


@feeds_api_bp.route('/api/feeds/<feed_id>', methods=['DELETE'])
@require_safe_origin
@require_auth
def api_delete_feed(feed_id):
    deleted = feed_manager.delete_feed(feed_id)
    if not deleted:
        return json_response({'error': 'Feed not found'}), 404

    return json_response({'ok': True})


@feeds_api_bp.route('/api/feeds/validate', methods=['POST'])
@require_safe_origin
@require_auth
def api_validate_feed():
    data, err = get_json_dict(request)
    if err:
        return json_response({'error': err}), 400
    url = data.get('url', '')

    ok, info = _fetch_and_parse_feed(url)
    if not ok:
        return json_response({'valid': False, 'error': info})

    return json_response({
        'valid': True,
        'title': info['title'],
        'entries': info['entries'],
    })


@feeds_api_bp.route('/api/feeds/<feed_id>/test-restore', methods=['POST'])
@require_safe_origin
@require_auth
def api_test_restore_feed(feed_id):
    """Otestuje feed živým stažením a při úspěchu jej znovu povolí + resetuje feed_health."""
    feeds = feed_manager.load_feeds()
    target = next((f for f in feeds if f.get('id') == feed_id), None)
    if not target:
        return json_response({'error': 'Feed not found'}), 404

    ok, info = _fetch_and_parse_feed(target.get('url', ''))
    if not ok:
        return json_response({'restored': False, 'error': info})

    if info.get('entries', 0) == 0:
        return json_response({'restored': False, 'error': 'Feed responded with 0 entries'})

    updated, err = feed_manager.update_feed(feed_id, enabled=True)
    if err:
        return json_response({'restored': False, 'error': err}), 500

    return json_response({
        'restored': True,
        'entries': info['entries'],
        'title': info['title'],
        'feed': updated,
    })
