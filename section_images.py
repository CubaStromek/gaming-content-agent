"""
Section Images - IGDB screenshoty pro Story Mode v mobilní appce.
Stahuje screenshoty z IGDB a ukládá je jako WP post meta
(gameinfo_section_images). Na webu se nezobrazují — jen v appce.

Před stažením z IGDB nejdřív hledá existující obrázky ve WP Media Library
podle názvu hry — šetří IGDB volání i WP storage.
"""

import html as html_module
import json
import re
import requests
import igdb_client
import wp_publisher
from logger import setup_logger

log = setup_logger(__name__)


def _slugify(text):
    """Převede název hry na URL-safe slug (např. 'GTA 6' → 'gta-6')."""
    text = text.lower().strip()
    text = re.sub(r'[^a-z0-9]+', '-', text)
    return text.strip('-') or 'game'


def find_screenshots_by_filename(game_name, max_count=5):
    """
    Dedup č. 1: hledá screenshoty podle deterministického filename slugu
    `<slug>-screenshot-N.jpg` jedním batch GETem (místo 5 sekvenčních volání).
    Vrací list (media_id, source_url) seřazený podle indexu 1..N, nebo None
    při nedostupnosti WP (timeout / connection error).
    """
    slug = _slugify(game_name)
    prefix = f"{slug}-screenshot-"
    try:
        resp = requests.get(
            wp_publisher._api_url('media'),
            headers=wp_publisher._auth_headers(),
            params={'search': f"{slug}-screenshot", 'per_page': 20, 'media_type': 'image'},
            timeout=10,
        )
        if resp.status_code == 403:
            log.warning("WP media search HTTP 403 pro '%s' — přeskakuji uploady", game_name)
            return None
        if resp.status_code != 200:
            return []
        by_idx = {}
        pat = re.compile(rf'^{re.escape(prefix)}(\d+)(?:-\d+)?(?:\.[a-z0-9]+)?$', re.I)
        for item in resp.json():
            slug_val = (item.get('slug') or '').lower()
            src = item.get('source_url') or ''
            src_base = src.rsplit('/', 1)[-1].lower() if src else ''
            m = pat.match(slug_val) or pat.match(src_base)
            if m and src:
                idx = int(m.group(1))
                if 1 <= idx <= max_count and idx not in by_idx:
                    by_idx[idx] = (item['id'], src)
        return [by_idx[i] for i in sorted(by_idx)]
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
        log.warning("WP media search (%s) pro '%s' — WP nedostupný, přeskakuji screenshoty",
                    type(exc).__name__, game_name)
        return None
    except Exception as e:
        log.warning("find_screenshots_by_filename selhal pro '%s': %s", game_name, e)
        return []


def find_existing_screenshots(game_name, min_count=3, max_count=5):
    """
    Dedup č. 2 (fallback): hledá obrázky podle title equals game_name přes WP search.
    Vrací list of (media_id, source_url), nebo prázdný list.
    Vrací None pokud WP není dostupný (timeout / connection error / 403).
    """
    try:
        resp = requests.get(
            wp_publisher._api_url('media'),
            headers=wp_publisher._auth_headers(),
            params={
                'search': game_name,
                'per_page': 50,
                'media_type': 'image',
                'orderby': 'date',
                'order': 'desc',
            },
            timeout=10,
        )
        if resp.status_code == 403:
            log.warning("WP media search HTTP 403 pro '%s' — přeskakuji uploady", game_name)
            return None
        if resp.status_code != 200:
            return []

        results = resp.json()
        # Filtruj jen obrázky, jejichž unescaped title skutečně odpovídá hře
        game_lower = game_name.lower().strip()
        matched = []
        for item in results:
            rendered = item.get('title', {}).get('rendered', '')
            title = html_module.unescape(rendered).lower().strip()
            if title == game_lower:
                src = item.get('source_url', '')
                if src:
                    matched.append((item['id'], src))

        if len(matched) >= min_count:
            log.info("WP cache hit pro '%s' (title): %d existujících obrázků", game_name, len(matched))
            return matched[:max_count]

        return []

    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
        log.warning("WP media search (%s) pro '%s' — WP nedostupný, přeskakuji upload screenshotů",
                    type(exc).__name__, game_name)
        return None  # None = WP nedostupný, nespouštět upload
    except Exception as e:
        log.warning("WP media search error pro '%s': %s", game_name, e)
        return []


def get_or_fetch_screenshots(game_name, max_count=5, preloaded_urls=None):
    """
    Hlavní entry point pro Story Mode screenshoty.
    1. Hledá existující ve WP Media Library (žádný upload)
    2. Fallback: stáhne z IGDB (nebo použije `preloaded_urls`) a uploadne do WP

    Vrací JSON string pro WP meta, nebo None.
    """
    if not game_name or game_name == 'N/A':
        return None

    # 1a. Filename-based dedup (deterministický slug — robustní vůči přepsaným titulkům)
    by_filename = find_screenshots_by_filename(game_name, max_count=max_count)
    if by_filename is None:
        return None
    if len(by_filename) >= 3:
        log.info("Screenshoty pro Story Mode: %d z WP cache (filename dedup)", len(by_filename))
        return build_section_images_meta(by_filename)

    # 1b. Title-based dedup (fallback pro starší obrázky bez deterministického filename)
    existing = find_existing_screenshots(game_name, min_count=3, max_count=max_count)
    if existing is None:
        return None
    if existing:
        log.info("Screenshoty pro Story Mode: %d z WP cache (title dedup)", len(existing))
        return build_section_images_meta(existing)

    # 2. Fallback stažení: IGDB → upload
    urls = preloaded_urls if preloaded_urls is not None else igdb_client.fetch_screenshots(game_name, max_count=max_count)
    if not urls:
        return None

    uploaded = []
    slug = _slugify(game_name)
    total = len(urls)
    for i, sc_url in enumerate(urls, 1):
        fname = f"{slug}-screenshot-{i}.jpg"
        alt = f"{game_name} — screenshot {i} of {total}"
        sc_id, sc_src, sc_err = wp_publisher.upload_media(
            sc_url,
            title=game_name,
            custom_filename=fname,
            alt_text=alt,
        )
        if sc_id and sc_src:
            uploaded.append((sc_id, sc_src))
        else:
            log.warning("Screenshot upload selhal: %s", sc_err)
            err_low = (sc_err or "").lower()
            if any(tok in err_low for tok in ("timeout", "connection", "cannot connect", "error 403")):
                log.warning("WP upload výpadek (%s) — přerušuji sérii uploadů pro '%s'", sc_err, game_name)
                break  # Prevence Fail2Ban banu při výpadku WP/VPN

    if not uploaded:
        return None

    log.info("Screenshoty pro Story Mode: %d uploadnuto (IGDB)", len(uploaded))
    return build_section_images_meta(uploaded)


def build_section_images_meta(uploaded_images):
    """
    Převede list uploadnutých screenshotů na JSON string pro WP post meta.

    Args:
        uploaded_images: list of (media_id, source_url) tuples

    Returns:
        JSON string pro uložení do gameinfo_section_images meta pole,
        nebo None pokud prázdný list.
    """
    if not uploaded_images:
        return None

    data = [{'media_id': mid, 'url': url} for mid, url in uploaded_images]
    return json.dumps(data)
