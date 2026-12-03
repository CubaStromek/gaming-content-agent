"""
Social Media Poster — postuje na X.com (Twitter) a Facebook Page.
Volán z auto_publish.py po úspěšné publikaci článku na WordPress.

Twitter: jen CZ (uživatel má jen českou mutaci)
Facebook: CZ stránka (GAMEfo) + EN stránka (GAMEFOen)
"""

import os
import random
import re
import time
from datetime import datetime

import config
from database import get_db
from logger import setup_logger

log = setup_logger(__name__)


# Časová okna pro rozložení social postů přes den
# Auto-publish běží v 8, 13, 19h — každé okno dostane max 1 social post
SOCIAL_SLOTS = {
    'morning':   (6, 12),   # 6:00–11:59 → run 8:00
    'afternoon': (12, 17),  # 12:00–16:59 → run 13:00
    'evening':   (17, 23),  # 17:00–22:59 → run 19:00
}

# Přechodné chyby bezpečné pro 1× retry (NIKDY neretryovat 4xx ani read-timeout
# po odeslání payloadu, kde by mohl vzniknout duplicitní post).
_RETRYABLE_ERROR_RE = re.compile(
    r'connection\s*reset|connection\s*aborted|remote\s*disconnected|'
    r'connect\s*timeout|temporary\s*failure|name\s*or\s*service|'
    r'\b(429|500|502|503|504)\b|temporarily\s*unavailable',
    re.IGNORECASE,
)


def get_current_slot():
    """Vrátí aktuální časový slot (morning/afternoon/evening) nebo None."""
    hour = datetime.now().hour
    for slot_name, (start, end) in SOCIAL_SLOTS.items():
        if start <= hour < end:
            return slot_name
    return None


def is_slot_used(slot_name):
    """Zkontroluje, jestli už byl daný slot dnes využitý."""
    today = datetime.now().strftime('%Y-%m-%d')
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM social_posts WHERE date = ? AND platform = ? ",
            (today, f'_slot_{slot_name}'),
        ).fetchone()
        return (row[0] if row else 0) > 0
    except Exception:
        log.exception("is_slot_used DB query failed for slot=%s", slot_name)
        return False
    finally:
        conn.close()


def get_today_social_count():
    """Vrátí počet social media postů (slotů) odeslaných dnes."""
    today = datetime.now().strftime('%Y-%m-%d')
    conn = get_db()
    try:
        # POZOR: '_' je v SQL LIKE wildcard — bez ESCAPE by matchoval
        # i běžné platformy ('twitter' apod.), proto escapujeme.
        row = conn.execute(
            "SELECT COUNT(*) FROM social_posts WHERE date = ? AND platform LIKE '\\_slot\\_%' ESCAPE '\\'",
            (today,),
        ).fetchone()
        return row[0] if row else 0
    except Exception:
        log.exception("get_today_social_count DB query failed")
        return 0
    finally:
        conn.close()


def log_social_post(platform, post_id, article_title):
    """Zaznamená odeslaný social post do DB."""
    now = datetime.now()
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO social_posts (date, platform, post_id, article_title, timestamp) VALUES (?, ?, ?, ?, ?)",
            (now.strftime('%Y-%m-%d'), platform, str(post_id) if post_id else None,
             article_title, now.strftime('%Y-%m-%dT%H:%M:%S')),
        )
        conn.commit()
    except Exception as e:
        log.warning("Nepodařilo se zalogovat social post: %s", e)
    finally:
        conn.close()


def _check_social_slot():
    """Zkontroluje časový slot a denní limit.

    Vrací (allowed: bool, slot: str | None, reason: str | None).
    """
    slot = get_current_slot()
    if not slot:
        log.info("Mimo social posting okno, přeskakuji")
        return False, None, 'outside_window'

    if is_slot_used(slot):
        log.info("Slot '%s' už dnes využitý, přeskakuji social posting", slot)
        return False, None, f'slot_used:{slot}'

    count = get_today_social_count()
    if count >= config.SOCIAL_DAILY_LIMIT:
        log.info("Denní limit social postů dosažen (%d/%d), přeskakuji",
                 count, config.SOCIAL_DAILY_LIMIT)
        return False, None, 'daily_limit_reached'

    log.info("Social posting: slot '%s' volný (%d/%d dnes)",
             slot, count, config.SOCIAL_DAILY_LIMIT)
    return True, slot, None


def can_post_social():
    """Zkontroluje, jestli aktuální časový slot ještě nemá social post
    a jestli není vyčerpaný denní limit (config.SOCIAL_DAILY_LIMIT).
    Rozloží posty přes den: 1x ráno, 1x odpoledne, 1x večer."""
    allowed, _, _ = _check_social_slot()
    return allowed


def random_delay():
    """Počká náhodnou dobu před social postem (aby to nevypadalo jako bot)."""
    low = min(config.SOCIAL_DELAY_MIN, config.SOCIAL_DELAY_MAX)
    high = max(config.SOCIAL_DELAY_MIN, config.SOCIAL_DELAY_MAX)
    delay = random.randint(low, high)
    log.info("Náhodný delay před social postem: %ds", delay)
    time.sleep(delay)


def _x_weighted_len(text: str) -> int:
    """Přibližná X/Twitter vážená délka znaků (emoji a CJK = 2, Latin/diakritika/interpunkce = 1)."""
    total = 0
    for ch in text:
        cp = ord(ch)
        if cp <= 0x10FF or (0x2000 <= cp <= 0x206F):
            total += 1
        else:
            total += 2
    return total


def _truncate_weighted(text: str, budget: int) -> str:
    """Zkrátí text na celé slovo + '…' tak, aby _x_weighted_len(vysledek) <= budget."""
    if budget <= 1:
        return ''
    if _x_weighted_len(text) <= budget:
        return text
    # Rezerva 1 znak pro '…'
    target = budget - 1
    acc = []
    used = 0
    for ch in text:
        w = 1 if (ord(ch) <= 0x10FF or 0x2000 <= ord(ch) <= 0x206F) else 2
        if used + w > target:
            break
        acc.append(ch)
        used += w
    cut = ''.join(acc).rstrip()
    last_space = cut.rfind(' ')
    if last_space > len(cut) // 2:
        cut = cut[:last_space].rstrip()
    return (cut + '…') if cut else ''


def _build_post_text(title, excerpt, url, hashtags, max_len=None, include_url=True):
    """Sestaví text postu. Pokud je max_len, zajistí váženou délku <= max_len."""
    title = (title or '').strip()
    excerpt = (excerpt or '').strip()
    hashtag_str = ' '.join(hashtags) if hashtags else ''
    url_line = f"👉 {url}" if (include_url and url) else ''

    if not max_len:
        parts = [f"🎮 {title}"]
        if excerpt:
            parts.append(excerpt)
        if url_line:
            parts.append(url_line)
        if hashtag_str:
            parts.append(hashtag_str)
        return '\n\n'.join(parts)

    header = f"🎮 {title}"
    tail_parts = [p for p in (url_line, hashtag_str) if p]
    tail = ('\n\n' + '\n\n'.join(tail_parts)) if tail_parts else ''

    # Pokud se nevejde ani header + tail, nejdřív omez hashtagy, pak zkrať title
    if _x_weighted_len(header + tail) > max_len:
        tail_parts = [p for p in (url_line,) if p]
        tail = ('\n\n' + '\n\n'.join(tail_parts)) if tail_parts else ''
        hashtag_str = ''
    if _x_weighted_len(header + tail) > max_len:
        title_budget = max_len - _x_weighted_len("🎮 ") - _x_weighted_len(tail)
        header = "🎮 " + _truncate_weighted(title, title_budget)

    # Spočítej přesnou zbývající kapacitu pro excerpt (včetně '\n\n' separátoru)
    fixed_len = _x_weighted_len(header + tail)
    remaining = max_len - fixed_len - 2  # 2 znaky za '\n\n' před excerptem
    if excerpt and remaining > 20:
        short_excerpt = _truncate_weighted(excerpt, remaining)
    else:
        short_excerpt = ''

    parts = [header]
    if short_excerpt:
        parts.append(short_excerpt)
    if url_line:
        parts.append(url_line)
    if hashtag_str:
        parts.append(hashtag_str)
    return '\n\n'.join(parts)


def post_to_twitter(text, image_path=None):
    """
    Postne tweet s textem a volitelně obrázkem.
    Tweety ZÁMĚRNĚ neobsahují link na článek — X downrankuje posty
    s externími odkazy (proto _build_post_text s include_url=False).
    Vrací (tweet_id, tweet_url) nebo (None, error_message).
    """
    if config.SOCIAL_DRY_RUN:
        log.info("[DRY RUN] Twitter post: %s", text[:100])
        return 'dry-run', 'https://x.com/dry-run'

    if not config.is_twitter_configured():
        return None, 'Twitter není nakonfigurován'

    try:
        import tweepy

        client = tweepy.Client(
            consumer_key=config.TWITTER_API_KEY,
            consumer_secret=config.TWITTER_API_SECRET,
            access_token=config.TWITTER_ACCESS_TOKEN,
            access_token_secret=config.TWITTER_ACCESS_TOKEN_SECRET,
        )

        media_id = None
        if image_path and os.path.exists(image_path):
            # V1.1 API pro upload médií (tweepy v2 Client nemá upload)
            auth = tweepy.OAuth1UserHandler(
                config.TWITTER_API_KEY,
                config.TWITTER_API_SECRET,
                config.TWITTER_ACCESS_TOKEN,
                config.TWITTER_ACCESS_TOKEN_SECRET,
            )
            api_v1 = tweepy.API(auth)
            media = api_v1.media_upload(filename=image_path)
            media_id = media.media_id
            log.info("Twitter media uploaded: %s", media_id)

        response = client.create_tweet(
            text=text,
            media_ids=[media_id] if media_id else None,
        )

        tweet_id = response.data['id']
        tweet_url = f"https://x.com/{config.TWITTER_USERNAME}/status/{tweet_id}"

        log.info("Tweet posted: %s", tweet_url)
        return tweet_id, tweet_url

    except Exception as e:
        log.error("Twitter post selhal: %s", e)
        return None, str(e)


def post_to_facebook(text, image_path=None, lang='cs'):
    """
    Postne na Facebook Page s textem a volitelně obrázkem.
    lang='cs' → GAMEfo stránka, lang='en' → GAMEFOen stránka.
    Vrací (post_id, post_url) nebo (None, error_message).
    """
    if lang == 'en':
        page_id = config.FACEBOOK_PAGE_ID_EN
        token = config.FACEBOOK_PAGE_TOKEN_EN
    else:
        page_id = config.FACEBOOK_PAGE_ID_CS
        token = config.FACEBOOK_PAGE_TOKEN_CS

    if config.SOCIAL_DRY_RUN:
        log.info("[DRY RUN] Facebook %s post: %s", lang.upper(), text[:100])
        return 'dry-run', f"https://facebook.com/{page_id or 'dry-run'}/dry-run"

    if not config.is_facebook_configured(lang):
        return None, f'Facebook ({lang}) není nakonfigurován'

    import requests

    try:
        if image_path and os.path.exists(image_path):
            endpoint = f"https://graph.facebook.com/v21.0/{page_id}/photos"
            with open(image_path, 'rb') as img:
                resp = requests.post(
                    endpoint,
                    data={'message': text, 'access_token': token},
                    files={'source': img},
                    timeout=30,
                )
        else:
            endpoint = f"https://graph.facebook.com/v21.0/{page_id}/feed"
            resp = requests.post(
                endpoint,
                data={'message': text, 'access_token': token},
                timeout=30,
            )

        try:
            body_json = resp.json() if resp.text else {}
        except ValueError:
            body_json = {}

        if resp.status_code != 200:
            error_msg = (body_json.get('error') or {}).get('message') or resp.text[:200]
            log.error("Facebook %s API error %d: %s", lang.upper(), resp.status_code, error_msg)
            return None, f"Facebook API {resp.status_code}: {error_msg}"

        post_id = body_json.get('id') or body_json.get('post_id', '')
        post_url = f"https://facebook.com/{post_id}" if post_id else ''

        log.info("Facebook %s post published: %s", lang.upper(), post_url)
        return post_id, post_url

    except Exception as e:
        log.error("Facebook %s post selhal: %s", lang.upper(), e)
        return None, str(e)


def _is_retryable_social_error(err) -> bool:
    """True jen pro zjevně přechodné síťové / 5xx / 429 chyby."""
    return bool(err and _RETRYABLE_ERROR_RE.search(str(err)))


def _post_with_retry(label, fn, *args, **kwargs):
    """Zavolá post_to_<platform>; při přechodné síťové/5xx chybě počká 30s a zkusí 1× znovu.

    Neretryuje 4xx chyby (auth/validace/duplicita) ani post-send ReadTimeout,
    aby nevznikaly duplicitní příspěvky.
    """
    post_id, post_url_or_err = fn(*args, **kwargs)
    if post_id is None and _is_retryable_social_error(post_url_or_err):
        log.warning("%s 1. pokus selhal (%s), čekám 30s a zkouším znovu",
                    label, post_url_or_err)
        time.sleep(30)
        post_id, post_url_or_err = fn(*args, **kwargs)
        if post_id is None:
            log.error("%s 2. pokus selhal: %s", label, post_url_or_err)
    return post_id, post_url_or_err


def post_to_all(title, excerpt, image_path, url, hashtags=None,
                en_title=None, en_excerpt=None, en_image_path=None, en_url=None,
                image_url=None):
    """
    Orchestrační funkce — postne na všechny nakonfigurované platformy.

    Twitter: jen CZ verze
    Facebook: CZ na GAMEfo, EN na GAMEFOen (pokud jsou k dispozici EN data)

    Denní limit: SOCIAL_DAILY_LIMIT (default 3) — počítá se 1 článek = 1 post
    (i když se postne na víc platforem najednou).
    Náhodný delay před postem: SOCIAL_DELAY_MIN–SOCIAL_DELAY_MAX sekund.
    V dry-run režimu se NEZAPISUJÍ záznamy ani sloty do SQLite.

    Vrací dict s výsledky.
    """
    results = {}

    # Kontrola slotu a denního limitu (slot uložíme před random_delay)
    allowed, reserved_slot, skip_reason = _check_social_slot()
    if not allowed:
        results['skipped'] = skip_reason
        return results

    dry_run = bool(config.SOCIAL_DRY_RUN)

    # Náhodný delay (přeskočí v dry-run režimu)
    if not dry_run:
        random_delay()

    # Twitter — jen CZ (max 280 vážených znaků)
    if config.is_twitter_configured() or dry_run:
        try:
            tw_text = _build_post_text(title, excerpt, url, hashtags, max_len=280, include_url=False)
            tw_id, tw_url = _post_with_retry('Twitter', post_to_twitter,
                                             tw_text, image_path=image_path)
            results['twitter'] = {'id': tw_id, 'url': tw_url}
            if tw_id and not dry_run:
                log_social_post('twitter', tw_id, title)
        except Exception as e:
            log.warning("Twitter posting selhalo: %s", e)
            results['twitter'] = {'id': None, 'url': str(e)}

    # Facebook CZ
    if config.is_facebook_configured('cs') or dry_run:
        try:
            fb_text = _build_post_text(title, excerpt, url, hashtags)
            fb_id, fb_url = _post_with_retry('Facebook CS', post_to_facebook,
                                             fb_text, image_path=image_path, lang='cs')
            results['facebook_cs'] = {'id': fb_id, 'url': fb_url}
            if fb_id and not dry_run:
                log_social_post('facebook_cs', fb_id, title)
        except Exception as e:
            log.warning("Facebook CZ posting selhalo: %s", e)
            results['facebook_cs'] = {'id': None, 'url': str(e)}

    # Facebook EN (pokud máme EN verzi článku)
    if en_title and en_url and (config.is_facebook_configured('en') or dry_run):
        try:
            fb_en_text = _build_post_text(en_title, en_excerpt or '', en_url, hashtags)
            fb_en_id, fb_en_url = _post_with_retry('Facebook EN', post_to_facebook,
                                                   fb_en_text, image_path=en_image_path, lang='en')
            results['facebook_en'] = {'id': fb_en_id, 'url': fb_en_url}
            if fb_en_id and not dry_run:
                log_social_post('facebook_en', fb_en_id, title)
        except Exception as e:
            log.warning("Facebook EN posting selhalo: %s", e)
            results['facebook_en'] = {'id': None, 'url': str(e)}

    # Zaloguj využití časového slotu (jen v ostrém režimu a když aspoň 1 platforma uspěla)
    if results and 'skipped' not in results and not dry_run:
        any_success = any(
            isinstance(v, dict) and v.get('id')
            for v in results.values()
        )
        if any_success and reserved_slot:
            log_social_post(f'_slot_{reserved_slot}', None, title)
        elif reserved_slot:
            log.warning("Slot '%s' NEoznačen — žádná platforma neuspěla (Twitter/FB CS/FB EN selhaly)",
                        reserved_slot)

    if not results:
        log.info("Žádná sociální síť není nakonfigurována, přeskakuji social posting")

    return results
