"""IGDB (Twitch) klient — primární zdroj herních obrázků.

Vznikl při totálním výpadku RAWG.io 2026-08-02/03 (celá origin infrastruktura
včetně status stránky, Cloudflare 522/521; RAWG je dlouhodobě neudržovaný).
IGDB provozuje Twitch/Amazon — spolehlivá infrastruktura, zdarma, limit 4 req/s.
RAWG byl 2026-08-12 z pipeline vyhozen — po výpadku nenaběhl a každé volání
končilo timeoutem (~20 s na článek, nula zachráněných obrázků).

Auth: OAuth2 client credentials na id.twitch.tv → Bearer token (platnost
~60 dní), cache v paměti procesu, při 401 jeden refresh + retry.

Setup credentials: https://dev.twitch.tv/console/apps → Register Your
Application (kategorie Application Integration, OAuth redirect http://localhost)
→ Client ID + Client Secret → .env IGDB_CLIENT_ID / IGDB_CLIENT_SECRET.
"""

import re
import threading
import time
import unicodedata

import requests

import config
import net_safety
from logger import setup_logger

log = setup_logger(__name__)

_REAL_REQUESTS_POST = requests.post

_TOKEN_URL = 'https://id.twitch.tv/oauth2/token'
_API_URL = 'https://api.igdb.com/v4'

# Velikosti: https://api-docs.igdb.com/#images
_SIZE_FEATURED = 't_1080p'          # artwork/screenshot pro featured image
_SIZE_SCREENSHOT = 't_screenshot_huge'  # 1280×720 pro Story Mode karty

_token_lock = threading.Lock()
_token = None
_token_expires_at = 0.0


def _http_post(url, **kwargs):
    """Použije keep-alive Session v produkci, ale respektuje monkeypatch `requests.post` v testech."""
    if requests.post is _REAL_REQUESTS_POST:
        return net_safety.get_http_session().post(url, **kwargs)
    return requests.post(url, **kwargs)


def is_configured():
    return bool(config.IGDB_CLIENT_ID and config.IGDB_CLIENT_SECRET)


def _get_token(force_refresh=False):
    """Bearer token z Twitch OAuth (client credentials), thread-safe cache do expirace."""
    global _token, _token_expires_at
    with _token_lock:
        if _token and not force_refresh and time.time() < _token_expires_at:
            return _token

        # Credentials v POST form body (`data=`), NIKOLI v URL `params=`
        resp = _http_post(
            _TOKEN_URL,
            data={
                'client_id': config.IGDB_CLIENT_ID,
                'client_secret': config.IGDB_CLIENT_SECRET,
                'grant_type': 'client_credentials',
            },
            timeout=10,
        )
        if resp.status_code != 200:
            log.warning("IGDB token error %d: %s", resp.status_code, resp.text[:150])
            return None

        data = resp.json()
        _token = data.get('access_token')
        # 60s rezerva před expirací, ať request neodejde s právě umírajícím tokenem
        _token_expires_at = time.time() + int(data.get('expires_in', 3600)) - 60
        return _token


def _query(endpoint, body):
    """POST na IGDB API. Vrací list výsledků, nebo None při chybě.

    Tělo se posílá jako UTF-8 bajty, ne str (ochrana proti Content-Length bugu
    u ne-ASCII názvů her). Zvládá 1× token refresh na 401 a 1× backoff na 429.
    """
    token = _get_token()
    if not token:
        return None

    payload = body.encode('utf-8')
    headers = {'Client-ID': config.IGDB_CLIENT_ID, 'Authorization': f'Bearer {token}'}
    resp = _http_post(f'{_API_URL}/{endpoint}', headers=headers, data=payload, timeout=10)

    if resp.status_code == 401:  # expirovaný/revokovaný token → 1× refresh
        token = _get_token(force_refresh=True)
        if not token:
            return None
        headers['Authorization'] = f'Bearer {token}'
        resp = _http_post(f'{_API_URL}/{endpoint}', headers=headers, data=payload, timeout=10)

    if resp.status_code == 429:  # IGDB limit 4 req/s → krátký backoff + retry
        retry_after = 0.6
        try:
            hdr = (getattr(resp, 'headers', None) or {}).get('Retry-After')
            if hdr:
                retry_after = min(5.0, max(0.2, float(hdr)))
        except (TypeError, ValueError):
            pass
        log.warning("IGDB rate limit 429 — čekám %.1fs a opakuji", retry_after)
        time.sleep(retry_after)
        resp = _http_post(f'{_API_URL}/{endpoint}', headers=headers, data=payload, timeout=10)

    if resp.status_code != 200:
        log.warning("IGDB API error %d: %s", resp.status_code, resp.text[:150])
        return None
    return resp.json()


def _image_url(image_id, size):
    return f'https://images.igdb.com/igdb/image/upload/{size}/{image_id}.jpg'


def _search_game(game_name, exact_only=False):
    """Najde hru podle názvu. Vrací dict s cover/screenshots/artworks, nebo None.

    Bere až 5 výsledků; při `exact_only=True` nejprve vyfiltruje výsledky přes
    `name_matches` a pak preferuje první se screenshoty nebo artworky (jinak by
    přesná shoda na 2. místě zanikla za jiným výsledkem s obrázky).
    """
    if not game_name or game_name == 'N/A':
        return None
    if not is_configured():
        return None

    safe_name = re.sub(r'["\\;]', ' ', game_name).strip()
    body = (
        f'search "{safe_name}"; '
        'fields name, cover.image_id, screenshots.image_id, artworks.image_id; '
        'limit 5;'
    )
    try:
        results = _query('games', body)
    except Exception as e:
        log.warning("IGDB search error for '%s': %s", game_name, e)
        return None

    if not results:
        return None

    candidates = results
    if exact_only:
        candidates = [g for g in results if name_matches(game_name, g.get('name', ''))]
        if not candidates:
            log.info("IGDB nenašel přesnou shodu pro '%s' (vrátil např. '%s') — obrázek zahozen",
                     game_name, results[0].get('name', '?'))
            return None

    for game in candidates:
        if game.get('screenshots') or game.get('artworks'):
            return game
    return candidates[0]


def _extract_featured_url(game, game_name):
    for key, size in (('artworks', _SIZE_FEATURED), ('screenshots', _SIZE_FEATURED)):
        items = game.get(key) or []
        if items and items[0].get('image_id'):
            log.info("IGDB image nalezen pro '%s' (%s)", game_name, key)
            return _image_url(items[0]['image_id'], size)

    cover = game.get('cover') or {}
    if cover.get('image_id'):
        log.info("IGDB image nalezen pro '%s' (cover)", game_name)
        return _image_url(cover['image_id'], 't_cover_big')

    return None


def _extract_screenshot_urls(game, max_count=5):
    return [
        _image_url(s['image_id'], _SIZE_SCREENSHOT)
        for s in (game.get('screenshots') or [])
        if s.get('image_id')
    ][:max_count]


def fetch_game_media(game_name, exact_only=False, max_screenshots=5):
    """Jedním IGDB dotazem získá featured URL i Story Mode screenshot URLs.

    Vrací {'featured_url': Optional[str], 'screenshot_urls': List[str]}.
    Eliminuje duplicitní `_search_game()` volání v publish_pipeline.
    """
    game = _search_game(game_name, exact_only=exact_only)
    if not game:
        return {'featured_url': None, 'screenshot_urls': []}
    return {
        'featured_url': _extract_featured_url(game, game_name),
        'screenshot_urls': _extract_screenshot_urls(game, max_count=max_screenshots),
    }


def _canon(text):
    """Název bez diakritiky, interpunkce a velikosti písmen pro porovnání."""
    text = unicodedata.normalize('NFKD', text or '')
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]+', ' ', text.lower()).strip()


def name_matches(query, found_name):
    """Je nalezená hra opravdu ta hledaná značka, nebo jen náhodný výsledek?"""
    q, found = _canon(query), _canon(found_name)
    return bool(q) and (found == q or found.startswith(q + ' '))


def search_game_image(game_name, exact_only=False):
    """Hlavní obrázek hry pro featured image. Vrací URL nebo None."""
    game = _search_game(game_name, exact_only=exact_only)
    if not game:
        return None
    return _extract_featured_url(game, game_name)


def search_games(query, limit=6, max_images=6):
    """Kandidáti pro ruční výběr obrázku v dashboardu.

    Vrací list dictů {id, name, background, screenshots} — tvar odpovídá
    tomu, co dřív vracelo RAWG (dashboard JS ho konzumuje beze změny).
    """
    if not query or not is_configured():
        return []

    safe_query = re.sub(r'["\\;]', ' ', query).strip()
    body = (
        f'search "{safe_query}"; '
        'fields name, cover.image_id, screenshots.image_id, artworks.image_id; '
        f'limit {int(limit)};'
    )
    try:
        results = _query('games', body)
    except Exception as e:
        log.warning("IGDB search error for '%s': %s", query, e)
        return []

    games = []
    for game in results or []:
        shots = [_image_url(s['image_id'], _SIZE_SCREENSHOT)
                 for s in (game.get('screenshots') or []) if s.get('image_id')]
        arts = [_image_url(a['image_id'], _SIZE_FEATURED)
                for a in (game.get('artworks') or []) if a.get('image_id')]
        images = (arts + shots)[:max_images]
        if not images:
            continue
        games.append({
            'id': game.get('id'),
            'name': game.get('name', ''),
            'background': images[0],
            'screenshots': images,
        })
    return games


def fetch_screenshots(game_name, max_count=5):
    """Screenshoty hry pro Story Mode. Vrací list URL (max max_count), [] při chybě."""
    game = _search_game(game_name)
    if not game:
        return []

    urls = [
        _image_url(s['image_id'], _SIZE_SCREENSHOT)
        for s in (game.get('screenshots') or [])
        if s.get('image_id')
    ][:max_count]

    if urls:
        log.info("IGDB screenshoty pro '%s': %d nalezeno", game_name, len(urls))
    return urls
