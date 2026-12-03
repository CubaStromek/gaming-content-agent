"""
Article Cleanup — mazání starých WP článků bez vazby na Game Page.
Smaže post + spárovaný překlad (CS↔EN) a následně jejich nesdílená média
(featured image + section images).
Články propojené s Game Page (gameinfo_game_pages meta) se NIKDY nesmažou.

Použití:
    python article_cleanup.py              # živý run (maže články starší 30 dní)
    python article_cleanup.py --dry-run    # jen loguje co by smazal
    python article_cleanup.py --days 14    # starší než 14 dní
"""

import argparse
import json
import os
from datetime import datetime, timedelta, timezone

import requests
import publish_pipeline
import wp_publisher
from brand_logos import BRAND_LOGOS
from database import get_db
from logger import setup_logger

log = setup_logger('article_cleanup')

CLEANUP_AFTER_DAYS = 30

# Sdílená brand loga (PlayStation/Xbox/Steam/EA/FromSoftware…) — používají je
# desítky článků jako featured image. Tato media ID se NIKDY nemažou.
PROTECTED_MEDIA_IDS = frozenset(BRAND_LOGOS.values())


def _gamefo_api_url(path):
    """URL pro custom gamefo/v1 endpointy."""
    base = wp_publisher.config.WP_URL.rstrip('/')
    return f"{base}/wp-json/gamefo/v1/{path.lstrip('/')}"


def fetch_old_posts(days=CLEANUP_AFTER_DAYS):
    """Stáhne všechny published posty starší než `days` dní (oba jazyky)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    headers = wp_publisher._auth_headers()
    all_posts = []
    page = 1

    while True:
        url = wp_publisher._api_url('posts')
        params = {
            'before': cutoff,
            'per_page': 100,
            'page': page,
            'status': 'publish',
            '_fields': 'id,title,date,meta,featured_media,lang',
        }

        try:
            resp = requests.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException as e:
            log.error("Chyba při stahování postů (strana %d): %s", page, e)
            break

        if resp.status_code == 400:
            # No more pages
            break

        if resp.status_code != 200:
            log.error("WP API vrátilo %d při stahování postů (strana %d)", resp.status_code, page)
            break

        try:
            posts = resp.json()
        except ValueError:
            log.error("Neplatný JSON při stahování postů (strana %d)", page)
            break
        if not isinstance(posts, list) or not posts:
            break

        all_posts.extend(posts)

        try:
            total_pages = int(resp.headers.get('X-WP-TotalPages', 1))
        except (TypeError, ValueError):
            total_pages = 1
        if page >= total_pages:
            break
        page += 1

    log.info("Nalezeno %d postů starších než %d dní", len(all_posts), days)
    return all_posts


def is_protected(post):
    """True pokud post má vazbu na Game Page (gameinfo_game_pages meta)."""
    meta = post.get('meta', {})
    if not isinstance(meta, dict):
        # Defenzivně: pokud meta chybí nebo má neočekávaný formát, přeskočit
        log.warning("Post #%d nemá meta pole — přeskakuji (defenzivní)", post['id'])
        return True

    game_pages = meta.get('gameinfo_game_pages', [])
    if not isinstance(game_pages, list):
        game_pages = []

    game_pages = [gp for gp in game_pages if gp]
    return len(game_pages) > 0


def get_translation_status(post_id):
    """Zjistí spárovaný překlad postu.

    Vrací (paired_id: int | None, ok: bool).
    Při `ok == False` (síťová chyba, HTTP != 200, neplatný JSON) se post NESMÍ
    mazat — překlad může mít Game Page ochranu!
    """
    headers = wp_publisher._auth_headers()
    url = _gamefo_api_url(f'post-translations/{post_id}')

    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code != 200:
            log.warning("Nelze zjistit překlad pro post #%d (HTTP %d)", post_id, resp.status_code)
            return None, False

        translations = resp.json()
        if not isinstance(translations, dict):
            log.warning("Neočekávaná odpověď post-translations pro #%d", post_id)
            return None, False
        for _lang, tid in translations.items():
            if tid and int(tid) != int(post_id):
                return int(tid), True
        return None, True
    except Exception as e:
        log.warning("Nelze zjistit překlad pro post #%d: %s", post_id, e)
        return None, False


def get_translation_id(post_id):
    """Zpětně kompatibilní wrapper: vrátí ID spárovaného překladu (nebo None)."""
    paired_id, _ok = get_translation_status(post_id)
    return paired_id


def get_post_details(post_id):
    """Stáhne detail postu (pro kontrolu meta překladu)."""
    headers = wp_publisher._auth_headers()
    url = wp_publisher._api_url(f'posts/{post_id}')
    params = {'_fields': 'id,title,date,meta,featured_media'}

    try:
        resp = requests.get(url, headers=headers, params=params, timeout=15)
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        log.warning("Nelze stáhnout post #%d: %s", post_id, e)

    return None


def is_media_used_elsewhere(media_id, owner_post_ids):
    """
    Zkontroluje přes autoritativní WP endpoint `/wp-json/gamefo/v1/media-usage/{id}`,
    jestli médium používá jakýkoli jiný post/page/CPT (v libovolném jazyce i draftu):
      - `_thumbnail_id` postmeta (featured image)
      - `gameinfo_section_images` postmeta (Story Mode)
      - `post_parent` attachmentu
      - inline výskyt v `post_content`

    Fail-safe: pokud endpoint není nasazený (404), selže síť nebo vrátí chybu,
    vrací True → médium se NEMAŽE (prevence rozbití sdílených obrázků).
    """
    headers = wp_publisher._auth_headers()
    owner_post_ids = {int(pid) for pid in (owner_post_ids or ()) if pid}

    try:
        resp = requests.get(
            _gamefo_api_url(f'media-usage/{int(media_id)}'),
            headers=headers,
            timeout=15,
        )
    except requests.RequestException as e:
        log.warning("  Nelze ověřit sdílení media #%d (síť): %s — nemažu", media_id, e)
        return True

    if resp.status_code == 404:
        log.warning(
            "  Endpoint gamefo/v1/media-usage/%d vrátil 404 (aktualizuj gamefo-polylang-rest.php na 1.4+) — nemažu",
            media_id,
        )
        return True
    if resp.status_code != 200:
        log.warning("  Nelze ověřit sdílení media #%d: HTTP %d — nemažu", media_id, resp.status_code)
        return True

    try:
        payload = resp.json()
    except ValueError:
        log.warning("  Neplatný JSON při ověření media #%d — nemažu", media_id)
        return True

    if not isinstance(payload, dict) or not isinstance(payload.get('used_by'), list):
        log.warning("  Neočekávaný formát media-usage pro #%d — nemažu", media_id)
        return True

    if payload.get('exists') is False:
        # Médium už ve WP neexistuje → delete_media(404) je no-op
        return False

    for pid in payload['used_by']:
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            return True
        if pid_int and pid_int not in owner_post_ids:
            log.info("  Media #%d používá jiný post #%d — nemažu", media_id, pid_int)
            return True

    return False


def collect_post_media_ids(post):
    """Vrátí set všech media ID patřících postu (featured_media + section_images)."""
    media_ids = set()
    if not isinstance(post, dict):
        return media_ids

    featured = post.get('featured_media', 0)
    if featured and int(featured) > 0:
        media_ids.add(int(featured))

    meta = post.get('meta', {})
    if isinstance(meta, dict):
        section_images_raw = meta.get('gameinfo_section_images', '')
        if section_images_raw and isinstance(section_images_raw, str):
            try:
                section_images = json.loads(section_images_raw)
                if isinstance(section_images, list):
                    for img in section_images:
                        mid = img.get('media_id') if isinstance(img, dict) else None
                        if mid and int(mid) > 0:
                            media_ids.add(int(mid))
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
    return media_ids


def delete_media(media_id, dry_run=False, owner_post_ids=None):
    """Smaže media attachment z WP. Vrátí True pokud úspěch.

    Chráněná brand loga (PROTECTED_MEDIA_IDS) se nikdy nemažou.
    Pokud je předáno `owner_post_ids`, před smazáním se ověří, že médium
    nepoužívá žádný jiný post — jinak se mazání přeskočí.
    """
    if not media_id or int(media_id) <= 0:
        return False
    media_id = int(media_id)

    if media_id in PROTECTED_MEDIA_IDS:
        log.info("  SKIP media #%d — chráněné brand logo", media_id)
        return False

    if owner_post_ids is not None and is_media_used_elsewhere(media_id, owner_post_ids):
        return False

    if dry_run:
        log.info("  [DRY-RUN] Smazal bych media #%d", media_id)
        return True

    headers = wp_publisher._auth_headers()
    url = wp_publisher._api_url(f'media/{media_id}')

    try:
        resp = requests.delete(url, headers=headers, params={'force': 'true'}, timeout=15)
        if resp.status_code in (200, 204):
            return True
        elif resp.status_code == 404:
            log.debug("  Media #%d již neexistuje (404)", media_id)
            return True
        else:
            log.warning("  Nelze smazat media #%d: HTTP %d", media_id, resp.status_code)
            return False
    except Exception as e:
        log.warning("  Chyba při mazání media #%d: %s", media_id, e)
        return False


def delete_post_media(post, dry_run=False, owner_post_ids=None):
    """Smaže featured image a section images postu. Vrátí počet smazaných."""
    count = 0
    if owner_post_ids is None:
        owner_post_ids = {post.get('id')}

    for mid in sorted(collect_post_media_ids(post)):
        if delete_media(mid, dry_run, owner_post_ids=owner_post_ids):
            count += 1
    return count


def delete_post(post_id, dry_run=False):
    """Smaže WP post (force = bypass trash). Vrátí True pokud úspěch."""
    if dry_run:
        log.info("  [DRY-RUN] Smazal bych post #%d", post_id)
        return True

    headers = wp_publisher._auth_headers()
    url = wp_publisher._api_url(f'posts/{post_id}')

    try:
        resp = requests.delete(url, headers=headers, params={'force': 'true'}, timeout=15)
        if resp.status_code in (200, 204):
            return True
        elif resp.status_code == 404:
            log.debug("  Post #%d již neexistuje (404)", post_id)
            return True
        else:
            log.error("  Nelze smazat post #%d: HTTP %d", post_id, resp.status_code)
            return False
    except Exception as e:
        log.error("  Chyba při mazání postu #%d: %s", post_id, e)
        return False


def log_cleanup(post_id, title, lang, paired_id, media_count, dry_run):
    """Zapíše záznam do cleanup_log tabulky."""
    db = None
    try:
        db = get_db()
        db.execute(
            """INSERT INTO cleanup_log
               (timestamp, post_id, post_title, lang, paired_post_id, media_deleted, dry_run)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (datetime.now().isoformat(), post_id, title, lang, paired_id, media_count, 1 if dry_run else 0)
        )
        db.commit()
    except Exception as e:
        log.warning("Nelze zapsat cleanup log: %s", e)
    finally:
        if db is not None:
            db.close()


def get_post_title(post):
    """Extrahuje titulek z WP REST API response."""
    title = post.get('title', {})
    if isinstance(title, dict):
        return title.get('rendered', f"Post #{post['id']}")
    return str(title)


def get_post_lang(post):
    """Vrátí jazyk postu (z Polylang)."""
    return post.get('lang', '??')


def run(dry_run=False, days=CLEANUP_AFTER_DAYS):
    """Hlavní entry point — najde a smaže staré články bez game page linku."""
    prefix = "[DRY-RUN] " if dry_run else ""
    log.info("=== %sArticle Cleanup START (starší než %d dní) ===", prefix, days)

    posts = fetch_old_posts(days)
    if not posts:
        log.info("Žádné staré posty k vyhodnocení.")
        return

    processed_ids = set()  # Abychom nezduplikovali páry
    deleted_count = 0
    skipped_count = 0
    media_count = 0

    for post in posts:
        post_id = post['id']
        if post_id in processed_ids:
            continue

        title = get_post_title(post)
        lang = get_post_lang(post)

        # Kontrola ochrany
        if is_protected(post):
            log.info("SKIP #%d [%s] \"%s\" — má Game Page link", post_id, lang, title)
            skipped_count += 1
            processed_ids.add(post_id)
            continue

        # Najdi spárovaný překlad — při chybě ověření NIKDY nemažeme
        paired_id, trans_ok = get_translation_status(post_id)
        if not trans_ok:
            log.warning("SKIP #%d [%s] \"%s\" — nelze ověřit překlad, přeskakuji",
                        post_id, lang, title)
            skipped_count += 1
            processed_ids.add(post_id)
            continue

        paired_post = None
        if paired_id:
            processed_ids.add(paired_id)
            paired_post = get_post_details(paired_id)
            if paired_post is None:
                log.warning("SKIP #%d [%s] \"%s\" — nelze ověřit překlad #%d, pár se nemaže",
                            post_id, lang, title, paired_id)
                skipped_count += 1
                processed_ids.add(post_id)
                continue
            if is_protected(paired_post):
                log.info("SKIP #%d [%s] \"%s\" — překlad #%d má Game Page link",
                         post_id, lang, title, paired_id)
                skipped_count += 1
                processed_ids.add(post_id)
                continue

        # Nejprve smazat post(y) — teprve při potvrzeném smazání mazat média
        log.info("%sDELETE #%d [%s] \"%s\"%s",
                 prefix, post_id, lang, title,
                 f" (+ překlad #{paired_id})" if paired_id else "")

        owner_ids = {post_id}
        if paired_id:
            owner_ids.add(paired_id)

        media_ids = collect_post_media_ids(post)
        if paired_post:
            media_ids |= collect_post_media_ids(paired_post)

        post_ok = delete_post(post_id, dry_run)
        paired_ok = delete_post(paired_id, dry_run) if paired_id else True
        if not (post_ok and paired_ok):
            log.error("Mazání postu #%d (překlad #%s) neúspěšné — média ponechána",
                      post_id, paired_id)
            processed_ids.add(post_id)
            continue

        # Smazat deduplikovaná nesdílená média
        mc = 0
        for mid in sorted(media_ids):
            if delete_media(mid, dry_run, owner_post_ids=owner_ids):
                mc += 1

        media_count += mc
        deleted_count += 1
        processed_ids.add(post_id)

        # Logovat do DB
        log_cleanup(post_id, title, lang, paired_id, mc, dry_run)

    log.info("=== %sArticle Cleanup DONE ===", prefix)
    log.info("Smazáno: %d článků (+ překlady), Přeskočeno: %d (game page / chyba), Média smazána: %d",
             deleted_count, skipped_count, media_count)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Cleanup starých WP článků bez Game Page linku')
    parser.add_argument('--dry-run', action='store_true',
                        help='Jen loguje co by smazal, nic nemaže')
    parser.add_argument('--days', type=int, default=CLEANUP_AFTER_DAYS,
                        help=f'Smazat posty starší než N dní (default: {CLEANUP_AFTER_DAYS})')
    args = parser.parse_args()

    with publish_pipeline.publish_lock(wait=True):
        run(dry_run=args.dry_run, days=args.days)
