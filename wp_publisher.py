"""
WordPress Publisher - WP REST API modul
Vytváří draft posty přes WP REST API s Basic Auth.
Podporuje kategorie, tagy, featured image upload a Polylang propojení.
"""

import base64
import hashlib
import re
import threading
import time
import unicodedata
from typing import Dict, List

import requests
import config
import net_safety
from logger import setup_logger

log = setup_logger(__name__)

_REAL_REQUESTS_GET = requests.get
_REAL_REQUESTS_POST = requests.post
_REAL_REQUESTS_DELETE = requests.delete

_MAX_IMAGE_DOWNLOAD_BYTES = 15 * 1024 * 1024  # 15 MB

# In-memory cache pro kategorie (per-language) a status tagy (chráněno lockem)
_cache_lock = threading.Lock()
_categories_cache = {}
_status_tags_cache = {'data': None, 'fetched_at': 0}
_top_tags_cache = {'data': None, 'fetched_at': 0}
_CACHE_TTL = 300  # 5 minut


def _http_get(url, **kwargs):
    if requests.get is _REAL_REQUESTS_GET:
        return net_safety.get_http_session().get(url, **kwargs)
    return requests.get(url, **kwargs)


def _http_post(url, **kwargs):
    if requests.post is _REAL_REQUESTS_POST:
        return net_safety.get_http_session().post(url, **kwargs)
    return requests.post(url, **kwargs)


def _http_delete(url, **kwargs):
    if requests.delete is _REAL_REQUESTS_DELETE:
        return net_safety.get_http_session().delete(url, **kwargs)
    return requests.delete(url, **kwargs)


def _sanitize_upload_filename(filename: str) -> str:
    """Vyčistí název souboru pro HTTP Content-Disposition hlavičku (ASCII-safe)."""
    name = unicodedata.normalize('NFKD', filename or '')
    name = ''.join(c for c in name if not unicodedata.combining(c))
    name = re.sub(r'[^A-Za-z0-9._-]+', '-', name).strip('.-')
    return name or 'media.jpg'


def _auth_headers():
    """Vrátí headers s Basic Auth pro WP REST API."""
    credentials = f"{config.WP_USER}:{config.WP_APP_PASSWORD}"
    token = base64.b64encode(credentials.encode()).decode()
    return {
        'Authorization': f'Basic {token}',
    }


def _api_url(path):
    """Sestaví plnou URL pro WP REST API."""
    base = config.WP_URL.rstrip('/')
    return f"{base}/wp-json/wp/v2/{path.lstrip('/')}"


def is_configured():
    """Wrapper pro config.is_wp_configured()."""
    return config.is_wp_configured()


def check_wp_available(timeout=8, attempts=2, retry_delay=5):
    """
    Rychlý test dostupnosti WP REST API (jeden lehký request).
    Vrací True pokud WP odpovídá, False při timeoutu nebo connection erroru.
    """
    for attempt in range(1, attempts + 1):
        retryable = False
        try:
            resp = _http_get(
                _api_url('posts'),
                headers=_auth_headers(),
                params={'per_page': 1},
                timeout=timeout,
            )
            if resp.status_code in (200, 201):
                if attempt > 1:
                    log.info("WP healthcheck OK až na %d. pokus", attempt)
                return True
            if resp.status_code >= 500:
                retryable = True
                log.warning("WP healthcheck: HTTP %d (pokus %d/%d)",
                            resp.status_code, attempt, attempts)
            else:
                log.error("WP healthcheck: HTTP %d — neopakuji "
                          "(401 = špatné heslo, 403 = Fail2Ban ban)",
                          resp.status_code)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            retryable = True
            log.warning("WP healthcheck: %s (pokus %d/%d)",
                        type(exc).__name__, attempt, attempts)
        except Exception:
            log.exception("WP healthcheck selhal nečekanou výjimkou")
            return False

        if not retryable:
            return False
        if attempt < attempts:
            time.sleep(retry_delay)

    return False


_GUTENBERG_WRAPS = {
    'p': ('<!-- wp:paragraph -->', '<!-- /wp:paragraph -->'),
    'h2': ('<!-- wp:heading -->', '<!-- /wp:heading -->'),
    'h3': ('<!-- wp:heading {"level":3} -->', '<!-- /wp:heading -->'),
    'h4': ('<!-- wp:heading {"level":4} -->', '<!-- /wp:heading -->'),
    'ul': ('<!-- wp:list -->', '<!-- /wp:list -->'),
    'ol': ('<!-- wp:list {"ordered":true} -->', '<!-- /wp:list -->'),
    'blockquote': ('<!-- wp:quote -->', '<!-- /wp:quote -->'),
    'hr': ('<!-- wp:separator -->', '<!-- /wp:separator -->'),
}


def _to_gutenberg_blocks(html: str) -> str:
    """Převede surové HTML na Gutenberg block markup.

    Používá BeautifulSoup → wrapuje pouze top-level elementy (přímé děti
    kořene). Tím se zabrání obalení <p> uvnitř <li> nebo <blockquote>.
    """
    from bs4 import BeautifulSoup, NavigableString, Comment

    # `html.parser` baseline — nevyžaduje lxml, neexpanduje boilerplate.
    soup = BeautifulSoup(f'<div id="__root__">{html}</div>', 'html.parser')
    root = soup.find('div', id='__root__')
    if root is None:
        return html

    parts: List[str] = []
    for child in list(root.children):
        # Comment je subclass NavigableString — musí jít první, jinak by
        # str(child) vrátil obsah bez `<!-- -->` delimitérů a Gutenberg block
        # markup (např. <!-- wp:embed ... -->) by se rozpadl na holý text.
        if isinstance(child, Comment):
            parts.append(f"<!--{child}-->")
            continue
        if isinstance(child, NavigableString):
            text = str(child)
            if text.strip():
                parts.append(text)
            continue
        tag = child.name.lower() if child.name else ''
        wrap = _GUTENBERG_WRAPS.get(tag)
        if wrap:
            open_tag, close_tag = wrap
            parts.append(f"{open_tag}\n{child}\n{close_tag}")
        else:
            parts.append(str(child))
    return '\n'.join(parts)


def strip_first_heading(html):
    """Odstraní první h1/h2 z HTML obsahu (WP zobrazuje title zvlášť).
    Zvládne i markdown artefakty (```html, # heading) před/místo HTML tagu."""
    # Nejdřív vyčisti markdown code fences a leading whitespace
    cleaned = re.sub(r'^\s*```html\s*\n?', '', html)
    cleaned = re.sub(r'```\s*$', '', cleaned, flags=re.MULTILINE)
    # Odstraň markdown heading (# Title) na začátku
    cleaned = re.sub(r'^\s*#{1,3}\s+.+\n?', '', cleaned, count=1)
    # Odstraň HTML h1/h2 na začátku
    cleaned = re.sub(r'^\s*<h[12][^>]*>.*?</h[12]>\s*', '', cleaned, count=1, flags=re.DOTALL)
    return cleaned


def get_categories(force_refresh=False, lang=None):
    """
    Fetch kategorií z WP REST API s in-memory cache (5 min).
    lang: 'cs', 'en' nebo None (všechny).
    Vrací (list, None) nebo (None, error_string).
    """
    cache_key = lang or '_all'
    now = time.time()
    with _cache_lock:
        cached = _categories_cache.get(cache_key)
        if not force_refresh and cached and cached['data'] is not None and (now - cached['fetched_at']) < _CACHE_TTL:
            return (cached['data'], None)

    try:
        if lang:
            base = config.WP_URL.rstrip('/')
            params = {'lang': lang}
            resp = _http_get(
                f"{base}/wp-json/gamefo/v1/categories",
                headers=_auth_headers(),
                params=params,
                timeout=10,
            )
            if resp.status_code != 200:
                return (None, f"WP API error {resp.status_code}: {resp.text[:200]}")

            result = resp.json()
        else:
            all_categories = []
            page = 1
            while True:
                resp = _http_get(
                    _api_url('categories'),
                    headers=_auth_headers(),
                    params={'per_page': 100, 'page': page},
                    timeout=10,
                )
                if resp.status_code != 200:
                    return (None, f"WP API error {resp.status_code}: {resp.text[:200]}")

                batch = resp.json()
                if not batch:
                    break
                all_categories.extend(batch)

                total_pages = int(resp.headers.get('X-WP-TotalPages', 1))
                if page >= total_pages:
                    break
                page += 1

            result = []
            for cat in all_categories:
                result.append({
                    'id': cat['id'],
                    'name': cat['name'],
                    'slug': cat['slug'],
                    'parent': cat['parent'],
                    'count': cat['count'],
                })

        result.sort(key=lambda c: (c['parent'], c['name']))

        with _cache_lock:
            _categories_cache[cache_key] = {
                'data': result,
                'fetched_at': time.time(),
            }

        return (result, None)

    except requests.exceptions.ConnectionError:
        return (None, f"Cannot connect to {config.WP_URL}")
    except requests.exceptions.Timeout:
        return (None, "WP API timeout")
    except Exception as e:
        return (None, f"Error fetching categories: {str(e)}")


def get_status_tags(force_refresh=False):
    """
    Fetch status tagů z custom gamefo endpointu.
    Vrací (list, None) nebo (None, error_string).
    """
    now = time.time()
    with _cache_lock:
        if not force_refresh and _status_tags_cache['data'] is not None and (now - _status_tags_cache['fetched_at']) < _CACHE_TTL:
            return (_status_tags_cache['data'], None)

    try:
        base = config.WP_URL.rstrip('/')
        resp = _http_get(
            f"{base}/wp-json/gamefo/v1/status-tags",
            headers=_auth_headers(),
            timeout=10,
        )
        if resp.status_code != 200:
            return (None, f"WP API error {resp.status_code}: {resp.text[:200]}")

        result = resp.json()
        with _cache_lock:
            _status_tags_cache['data'] = result
            _status_tags_cache['fetched_at'] = time.time()
        return (result, None)

    except requests.exceptions.ConnectionError:
        return (None, f"Cannot connect to {config.WP_URL}")
    except requests.exceptions.Timeout:
        return (None, "WP API timeout")
    except Exception as e:
        return (None, f"Error fetching status tags: {str(e)}")


def _find_existing_media(filename):
    """
    Hledá existující media položku v WP podle filename.
    Vrací (media_id, source_url) nebo (None, None).
    """
    try:
        search_name = (filename.rsplit('.', 1)[0] if '.' in filename else filename).lower()
        resp = _http_get(
            _api_url('media'),
            headers=_auth_headers(),
            params={'search': search_name, 'per_page': 5},
            timeout=10,
        )
        if resp.status_code == 200:
            for item in resp.json():
                slug = item.get('slug', '')
                src = item.get('source_url', '')
                src_basename = src.rsplit('/', 1)[-1].lower() if src else ''
                slug_matches = (
                    slug == search_name
                    or (slug.startswith(search_name + '-')
                        and slug[len(search_name) + 1:].isdigit())
                )
                if slug_matches or src_basename == filename.lower():
                    return (item['id'], src)
    except Exception:
        log.exception("find_existing_media failed for filename=%s", filename)
    return (None, None)


def upload_media(image_url, title="", custom_filename="", alt_text="", image_bytes=None, content_type=None):
    """
    Stáhne obrázek z URL (nebo použije předstažené `image_bytes`) a uploadne ho do WP media library.
    Pokud media se stejným filename už existuje, vrátí existující.
    Vrací (media_id, source_url, None) nebo (None, None, error_string).
    """
    try:
        from urllib.parse import urlparse

        if custom_filename:
            filename = _sanitize_upload_filename(custom_filename)
        else:
            path = urlparse(image_url).path
            raw_name = path.split('/')[-1] if '/' in path else ''
            if raw_name and '.' in raw_name:
                filename = _sanitize_upload_filename(raw_name)
            else:
                # Deterministický hash URL místo generického 'image.jpg' (zabrání falešnému dedupu)
                url_hash = hashlib.sha256(image_url.encode('utf-8')).hexdigest()[:12]
                filename = f"img-{url_hash}.jpg"

        # Dedup: zkontroluj jestli stejný soubor už v WP médiích existuje
        existing_id, existing_url = _find_existing_media(filename)
        if existing_id:
            return (existing_id, existing_url, None)

        if image_bytes is None:
            img_resp = _http_get(image_url, timeout=15, stream=True)
            try:
                if img_resp.status_code != 200:
                    return (None, None, f"Cannot download image: HTTP {img_resp.status_code}")

                raw_ctype = (img_resp.headers.get('Content-Type') or 'image/jpeg').split(';')[0].strip().lower()
                if isinstance(img_resp, requests.Response):
                    if not raw_ctype.startswith('image/'):
                        return (None, None, f"Unsupported image content type: {raw_ctype}")
                    buf = bytearray()
                    for chunk in img_resp.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        buf.extend(chunk)
                        if len(buf) > _MAX_IMAGE_DOWNLOAD_BYTES:
                            return (None, None, "Image exceeds 15 MB limit")
                    image_bytes = bytes(buf)
                else:
                    image_bytes = img_resp.content
                content_type = raw_ctype
            finally:
                if hasattr(img_resp, 'close'):
                    img_resp.close()
        else:
            content_type = (content_type or 'image/jpeg').split(';')[0].strip().lower()

        if '.' not in filename:
            ext = content_type.split('/')[-1].replace('jpeg', 'jpg')
            ext = re.sub(r'[^a-z0-9]', '', ext) or 'jpg'
            filename = f"{filename}.{ext}"

        headers = _auth_headers()
        headers['Content-Disposition'] = f'attachment; filename="{filename}"'
        headers['Content-Type'] = content_type

        resp = _http_post(
            _api_url('media'),
            headers=headers,
            data=image_bytes,
            timeout=30,
        )

        if resp.status_code not in (200, 201):
            return (None, None, f"WP media upload error {resp.status_code}: {resp.text[:200]}")

        media_data = resp.json()
        media_id = media_data['id']
        source_url = media_data.get('source_url', '')

        if title:
            effective_alt = alt_text.strip() if alt_text else title
            title_set = False
            for attempt in range(2):
                try:
                    title_resp = _http_post(
                        _api_url(f'media/{media_id}'),
                        headers=_auth_headers(),
                        json={'title': title, 'alt_text': effective_alt},
                        timeout=10,
                    )
                    if title_resp.status_code in (200, 201):
                        title_set = True
                        break
                    log.warning("Title update HTTP %d (attempt %d) pro media %d", title_resp.status_code, attempt + 1, media_id)
                except Exception as e:
                    log.warning("Title update error (attempt %d) pro media %d: %s", attempt + 1, media_id, e)
                time.sleep(1)

            if not title_set:
                log.error("Title update selhal pro media %d ('%s') — mažu, aby vznikl konzistentní stav pro příští dedup", media_id, title)
                try:
                    _http_delete(
                        _api_url(f'media/{media_id}'),
                        headers=_auth_headers(),
                        params={'force': 'true'},
                        timeout=10,
                    )
                except Exception as e:
                    log.warning("Rollback delete media %d selhal: %s", media_id, e)
                return (None, None, "Media title update failed (rolled back)")

        return (media_id, source_url, None)

    except requests.exceptions.Timeout:
        return (None, None, "Image upload timeout")
    except Exception as e:
        return (None, None, f"Media upload error: {str(e)}")


def upload_media_file(file_data, filename, content_type, caption="", alt_text=""):
    """
    Uploadne soubor (bytes) do WP media library s volitelným popiskem a alt textem.
    Vrací (media_id, None) nebo (None, error_string).
    """
    try:
        safe_name = _sanitize_upload_filename(filename)
        headers = _auth_headers()
        headers['Content-Disposition'] = f'attachment; filename="{safe_name}"'
        headers['Content-Type'] = content_type

        resp = _http_post(
            _api_url('media'),
            headers=headers,
            data=file_data,
            timeout=30,
        )

        if resp.status_code not in (200, 201):
            return (None, f"WP media upload error {resp.status_code}: {resp.text[:200]}")

        media_data = resp.json()
        media_id = media_data['id']

        if caption or alt_text:
            update_data = {}
            if caption:
                update_data['caption'] = caption
            if alt_text:
                update_data['alt_text'] = alt_text
            meta_resp = _http_post(
                _api_url(f'media/{media_id}'),
                headers=_auth_headers(),
                json=update_data,
                timeout=10,
            )
            if meta_resp.status_code not in (200, 201):
                log.warning("Caption/alt update pro media %d vrátil HTTP %d", media_id, meta_resp.status_code)

        return (media_id, None)

    except requests.exceptions.Timeout:
        return (None, "Image upload timeout")
    except Exception as e:
        return (None, f"Media upload error: {str(e)}")


def _slugify_tag(name: str) -> str:
    """Replikace WP sanitize_title — NFKD transliterace diakritiky, lowercase, pomlčky."""
    s = unicodedata.normalize('NFKD', (name or '').strip())
    s = ''.join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r'[\s_]+', '-', s)
    s = re.sub(r'[^a-z0-9\-]+', '', s)
    s = re.sub(r'-+', '-', s).strip('-')
    return s


def _resolve_tag_ids(tag_names, lang=None):
    """
    Převede seznam tag názvů na WP tag IDs (1 batch GET + M POST pro chybějící).
    Při zadaném `lang` předává parametr do WP (podporováno v gamefo-polylang-rest v1.4+).
    """
    if not tag_names:
        return ([], None)

    cleaned = [t.strip() for t in tag_names if t and t.strip()]
    if not cleaned:
        return ([], None)

    headers = _auth_headers()

    slug_to_name: Dict[str, str] = {}
    ordered_slugs: List[str] = []
    for name in cleaned:
        slug = _slugify_tag(name)
        if not slug or slug in slug_to_name:
            continue
        slug_to_name[slug] = name
        ordered_slugs.append(slug)

    if not ordered_slugs:
        return ([], None)

    # U EN pod Polylangem mívají duplicitní tagy suffix -en — zahrň obě varianty do batch GET
    query_slugs = list(ordered_slugs)
    if lang == 'en':
        for s in ordered_slugs:
            en_s = f"{s}-en"
            if en_s not in query_slugs:
                query_slugs.append(en_s)

    found_by_slug: Dict[str, int] = {}
    try:
        params = {'slug': ','.join(query_slugs), 'per_page': 100}
        if lang:
            params['lang'] = lang
        resp = _http_get(
            _api_url('tags'),
            headers=headers,
            params=params,
            timeout=15,
        )
        if resp.status_code == 200:
            for t in resp.json():
                slug = t.get('slug', '')
                if slug:
                    found_by_slug[slug] = t['id']
        else:
            log.warning("Tag batch GET vrátil HTTP %s; chybějící tagy zkusím založit přes POST", resp.status_code)
    except Exception:
        log.exception("Tag batch GET selhal pro slugs=%s", ordered_slugs[:5])

    tag_ids: List[int] = []
    for slug in ordered_slugs:
        tag_id = (found_by_slug.get(f"{slug}-en") if lang == 'en' else None) or found_by_slug.get(slug)
        if tag_id is not None:
            tag_ids.append(tag_id)
            continue

        try:
            payload_body = {'name': slug_to_name[slug]}
            if lang:
                payload_body['lang'] = lang
            resp = _http_post(
                _api_url('tags'),
                headers=headers,
                json=payload_body,
                timeout=10,
            )
            if resp.status_code in (200, 201):
                tag_ids.append(resp.json()['id'])
            elif resp.status_code == 400:
                payload = resp.json() if resp.content else {}
                existing_id = payload.get('data', {}).get('term_id')
                if existing_id:
                    tag_ids.append(existing_id)
                else:
                    log.warning("Tag '%s' POST 400 bez term_id: %s", slug_to_name[slug], payload)
            else:
                log.warning("Tag '%s' POST vrátil HTTP %s", slug_to_name[slug], resp.status_code)
        except Exception:
            log.exception("Vytvoření tagu '%s' selhalo", slug_to_name[slug])
            continue

    return (tag_ids, None)


def get_top_tags(limit=30, force_refresh=False):
    """
    Vrátí top N tagů dle počtu článků (napříč všemi jazyky).
    """
    now = time.time()
    with _cache_lock:
        if not force_refresh and _top_tags_cache['data'] is not None and (now - _top_tags_cache['fetched_at']) < _CACHE_TTL:
            return _top_tags_cache['data'][:limit]

    try:
        resp = _http_get(
            _api_url('tags'),
            headers=_auth_headers(),
            params={
                'per_page': 100,
                'orderby': 'count',
                'order': 'desc',
                'hide_empty': 'true',
                '_fields': 'name,count',
            },
            timeout=10,
        )
        if resp.status_code != 200:
            return []
        merged = {}
        for t in resp.json():
            key = t['name'].strip().lower()
            if key in merged:
                merged[key]['count'] += t['count']
            else:
                merged[key] = {'name': t['name'].strip(), 'count': t['count']}
        tags = sorted(merged.values(), key=lambda x: x['count'], reverse=True)
        with _cache_lock:
            _top_tags_cache['data'] = tags
            _top_tags_cache['fetched_at'] = now
        return tags[:limit]
    except Exception:
        log.exception("get_top_tags selhal")
        return []


def _normalize_title_for_match(s: str) -> str:
    """Normalizuje WP wptexturize znaky (’→', “”„→", –—→-, …→...) pro srovnání titulků."""
    s = (s or '').strip()
    s = s.replace('\u2019', "'").replace('\u2018', "'").replace('\u201a', "'")
    s = s.replace('\u201c', '"').replace('\u201d', '"').replace('\u201e', '"')
    s = s.replace('\u2013', '-').replace('\u2014', '-').replace('\u2026', '...')
    return ' '.join(s.split())


def _find_recent_post_by_title(title, lang=None, max_age_seconds=600):
    """Hledá čerstvě vytvořený post se stejným titulkem (odolné vůči wptexturize).

    Používá se po timeoutu / connection erroru POSTu na /posts (idempotence).
    """
    try:
        import html as html_module
        from datetime import datetime, timezone

        params = {
            'search': title,
            'per_page': 5,
            'status': 'publish,draft',
            'orderby': 'date',
            'order': 'desc',
            'context': 'edit',
        }
        if lang:
            params['lang'] = lang
        resp = _http_get(
            _api_url('posts'),
            headers=_auth_headers(),
            params=params,
            timeout=15,
        )
        if resp.status_code != 200:
            return None
        target_norm = _normalize_title_for_match(title)
        for post in resp.json():
            title_obj = post.get('title') or {}
            raw_title = title_obj.get('raw') or ''
            rendered_title = html_module.unescape(title_obj.get('rendered', ''))
            if (_normalize_title_for_match(raw_title) != target_norm
                    and _normalize_title_for_match(rendered_title) != target_norm):
                continue
            date_gmt = post.get('date_gmt')
            if date_gmt:
                created = datetime.fromisoformat(date_gmt.rstrip('Z')).replace(tzinfo=timezone.utc)
                age = (datetime.now(timezone.utc) - created).total_seconds()
                if age > max_age_seconds:
                    continue
            return post
    except Exception:
        log.exception("Kontrola existence postu po timeoutu selhala pro '%s'", title[:60])
    return None


def create_draft(title, content, category_ids=None, tag_names=None, lang=None, featured_image_id=None, status_tag=None, source_info=None, status='draft', focus_keyword=None, section_images=None, meta_description=None, story_cards=None):
    """
    Vytvoří draft/publish post na WP.
    Vrací ({id, edit_url, view_url}, None) nebo (None, error_string).
    """
    try:
        tag_ids = []
        if tag_names:
            tag_ids, _ = _resolve_tag_ids(tag_names, lang=lang)

        content = _to_gutenberg_blocks(content)

        post_data = {
            'title': title,
            'content': content,
            'status': status,
        }

        if category_ids:
            post_data['categories'] = category_ids

        if tag_ids:
            post_data['tags'] = tag_ids

        if featured_image_id:
            post_data['featured_media'] = featured_image_id

        meta = {}
        if status_tag:
            meta['gameinfo_status_tag'] = status_tag
        if source_info:
            meta['gameinfo_source'] = source_info
        if section_images:
            meta['gameinfo_section_images'] = section_images
        if story_cards:
            meta['gameinfo_story_cards'] = story_cards
        if meta:
            post_data['meta'] = meta

        if lang:
            post_data['lang'] = lang

        post = None
        try:
            resp = _http_post(
                _api_url('posts'),
                headers=_auth_headers(),
                json=post_data,
                timeout=30,
            )
            if resp.status_code not in (200, 201):
                return (None, f"WP API error {resp.status_code}: {resp.text[:300]}")
            post = resp.json()
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as net_exc:
            # Timeout / NAT reset ≠ post nevznikl — ověř existenci titulkem.
            # Při nalezení NEvracíme předčasně, aby se zapsala i Rank Math SEO meta.
            log.warning("POST /posts %s — ověřuji, jestli post '%s' přesto nevznikl",
                        type(net_exc).__name__, title[:60])
            existing = _find_recent_post_by_title(title, lang=lang)
            if existing:
                log.info("Post po síťové chybě nalezen (ID: %d) — doplním SEO meta a pokračuji",
                         existing['id'])
                post = existing
            else:
                if isinstance(net_exc, requests.exceptions.Timeout):
                    return (None, "WP API timeout")
                return (None, f"Cannot connect to {config.WP_URL}")

        post_id = post['id']

        assigned_cats = post.get('categories', [])
        if category_ids and assigned_cats and set(category_ids) != set(assigned_cats):
            log.warning("Category mismatch for post %d: sent=%s, assigned=%s, lang=%s",
                        post_id, category_ids, assigned_cats, lang)

        # Rank Math meta (focus keyword + description) přes Rank Math REST API
        rm_meta = {}
        if focus_keyword:
            rm_meta['rank_math_focus_keyword'] = focus_keyword
        if meta_description:
            rm_meta['rank_math_description'] = meta_description
        if rm_meta:
            try:
                rm_url = config.WP_URL.rstrip('/') + '/wp-json/rankmath/v1/updateMeta'
                rm_resp = _http_post(
                    rm_url,
                    headers={**_auth_headers(), 'Content-Type': 'application/json'},
                    json={
                        'objectType': 'post',
                        'objectID': post_id,
                        'meta': rm_meta,
                    },
                    timeout=10,
                )
                if rm_resp.status_code == 200:
                    fields = ', '.join(k.replace('rank_math_', '') for k in rm_meta.keys())
                    log.info("Rank Math meta set (%s) for post %d", fields, post_id)
                else:
                    log.warning("Rank Math meta failed (%d) for post %d: %s",
                                rm_resp.status_code, post_id, rm_resp.text[:200])
            except Exception as e:
                log.warning("Rank Math meta error for post %d: %s", post_id, e)

        wp_base = config.WP_URL.rstrip('/')
        edit_url = f"{wp_base}/wp-admin/post.php?post={post_id}&action=edit"
        view_url = post.get('link', f"{wp_base}/?p={post_id}")

        return ({
            'id': post_id,
            'edit_url': edit_url,
            'view_url': view_url,
        }, None)

    except requests.exceptions.ConnectionError:
        return (None, f"Cannot connect to {config.WP_URL}")
    except requests.exceptions.Timeout:
        return (None, "WP API timeout")
    except Exception as e:
        return (None, f"Error creating draft: {str(e)}")


def link_translations(post_id_cs, post_id_en, attempts=2, retry_delay=0.5):
    """
    Propojí CS a EN posty přes custom GameFo Polylang REST endpoint (s 1× retry na 5xx/síť).
    Vrací (True, None) nebo (None, error_string).
    """
    base = config.WP_URL.rstrip('/')
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            resp = _http_post(
                f"{base}/wp-json/gamefo/v1/link-translations",
                headers=_auth_headers(),
                json={'cs': post_id_cs, 'en': post_id_en},
                timeout=10,
            )
            if resp.status_code in (200, 201):
                return (True, None)
            last_err = f"Failed to link translations: {resp.status_code}: {resp.text[:200]}"
            if resp.status_code < 500:
                return (None, last_err)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            last_err = f"Error linking translations: {str(e)}"
        except Exception as e:
            return (None, f"Error linking translations: {str(e)}")

        if attempt < attempts:
            time.sleep(retry_delay)

    return (None, last_err)
