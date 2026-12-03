"""
Sprava RSS feedu s JSON perzistenci
CRUD operace + seed z config.RSS_FEEDS pri prvnim spusteni
"""

import contextlib
import fcntl
import json
import os
import re
import tempfile
import threading
from datetime import datetime, timedelta
from urllib.parse import urlparse

import config
import feed_health
from logger import setup_logger

log = setup_logger(__name__)

FEEDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "custom_feeds.json")
_thread_lock = threading.RLock()
_SELF_HEAL_INTERVAL_DAYS = 7


@contextlib.contextmanager
def _feeds_lock():
    """Kombinovaný thread + POSIX fcntl zámek nad `FEEDS_FILE` proti souběhu web_app a auto_publish."""
    lock_path = f"{FEEDS_FILE}.lock"
    with _thread_lock:
        os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
        fp = open(lock_path, "a")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            fp.close()


class FeedsFileError(RuntimeError):
    """Soubor s feedy existuje, ale nejde načíst/parsovat.

    Záměrně se NEpřepisuje defaulty — uživatelem spravovaný seznam feedů by se
    tím nenávratně ztratil. Volající (pipeline, web API) musí selhat nahlas.
    """


def _generate_id(name):
    """Vytvori slug ID z nazvu feedu"""
    slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    return slug or 'feed'


def _ensure_unique_id(feed_id, existing_ids):
    """Zajisti unikatni ID pridanim suffixu"""
    if feed_id not in existing_ids:
        return feed_id
    counter = 2
    while f"{feed_id}-{counter}" in existing_ids:
        counter += 1
    return f"{feed_id}-{counter}"


def load_feeds():
    """Nacte feedy z JSON. Pokud soubor neexistuje, vytvori ho z config.RSS_FEEDS.

    Pokud soubor existuje, ale nejde precist/parsovat, vyhodi FeedsFileError —
    NIKDY soubor nesmi prepsat defaulty (ztrata uzivatelskych feedu). Volajici
    (add_feed/update_feed/web API) pak selzou nahlas misto tiche ztraty dat.
    """
    if os.path.exists(FEEDS_FILE):
        try:
            with open(FEEDS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            return data.get("feeds", [])
        except (json.JSONDecodeError, OSError, ValueError) as e:
            log.error("Chyba pri nacitani feedu z %s: %s", FEEDS_FILE, e)
            raise FeedsFileError(
                f"Soubor {FEEDS_FILE} existuje, ale nejde nacist: {e}. "
                "Oprav ho rucne — nebude prepsan defaulty."
            ) from e

    # Seed z configu (jen kdyz soubor fyzicky neexistuje)
    feeds = []
    used_ids = set()
    for item in config.RSS_FEEDS:
        feed_id = _generate_id(item["name"])
        feed_id = _ensure_unique_id(feed_id, used_ids)
        used_ids.add(feed_id)
        feeds.append({
            "id": feed_id,
            "name": item["name"],
            "url": item["url"],
            "lang": item["lang"],
            "enabled": True,
        })

    save_feeds(feeds)
    return feeds


def save_feeds(feeds):
    """Ulozi feedy do JSON souboru atomicky (temp soubor + os.replace).

    Zapisovat primo do FEEDS_FILE neni bezpecne — pad procesu uprostred zapisu
    by nechal soubor zkraceny/nevalidni. os.replace() je na POSIX atomicky.
    """
    data = {
        "last_updated": datetime.now().isoformat(),
        "feeds": feeds,
    }
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            dir=os.path.dirname(FEEDS_FILE), prefix=".custom_feeds_", suffix=".tmp"
        )
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, FEEDS_FILE)
        tmp_path = None
        return True
    except Exception as e:
        log.error("Chyba pri ukladani feedu: %s", e)
        return False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def get_enabled_feeds():
    """Vrati pouze aktivni feedy ve formatu pro rss_scraper (list of dicts s name/url/lang)"""
    feeds = load_feeds()
    return [
        {"name": f["name"], "url": f["url"], "lang": f["lang"]}
        for f in feeds if f.get("enabled", True)
    ]


def _validate_feed(name, url, lang, feeds=None, exclude_id=None):
    """Validuje feed data. Vraci chybovou hlasku nebo None."""
    if not isinstance(name, str) or not name.strip():
        return "Name is required"
    if not isinstance(url, str) or not url.strip():
        return "URL is required"
    cleaned_url = url.strip()
    parsed = urlparse(cleaned_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "URL must be a valid http:// or https:// address"
    if lang not in ("en", "cs"):
        return "Lang must be 'en' or 'cs'"

    # Unikatni URL
    if feeds:
        for f in feeds:
            if f["url"] == cleaned_url and f["id"] != exclude_id:
                return "Feed with this URL already exists"

    return None


def add_feed(name, url, lang):
    """Prida novy feed. Vraci (feed, None) nebo (None, error)."""
    with _feeds_lock():
        feeds = load_feeds()
        error = _validate_feed(name, url, lang, feeds)
        if error:
            return None, error

        existing_ids = {f["id"] for f in feeds}
        feed_id = _generate_id(name.strip())
        feed_id = _ensure_unique_id(feed_id, existing_ids)

        feed = {
            "id": feed_id,
            "name": name.strip(),
            "url": url.strip(),
            "lang": lang,
            "enabled": True,
        }
        feeds.append(feed)
        if not save_feeds(feeds):
            return None, "Failed to persist feeds file"
        return feed, None


def update_feed(feed_id, **kwargs):
    """Aktualizuje existujici feed. Vraci (feed, None) nebo (None, error)."""
    with _feeds_lock():
        feeds = load_feeds()

        target = None
        for f in feeds:
            if f["id"] == feed_id:
                target = f
                break

        if not target:
            return None, "Feed not found"

        old_name = target["name"]
        was_enabled = bool(target.get("enabled", True))

        name = kwargs.get("name", target["name"])
        url = kwargs.get("url", target["url"])
        lang = kwargs.get("lang", target["lang"])

        error = _validate_feed(name, url, lang, feeds, exclude_id=feed_id)
        if error:
            return None, error

        new_name = name.strip()
        target["name"] = new_name
        target["url"] = url.strip()
        target["lang"] = lang

        re_enabled = False
        if "enabled" in kwargs:
            new_enabled = bool(kwargs["enabled"])
            target["enabled"] = new_enabled
            if new_enabled and not was_enabled:
                target.pop("auto_disabled", None)
                re_enabled = True

        if not save_feeds(feeds):
            return None, "Failed to persist feeds file"

    # Mimo file lock: synchronizace SQLite feed_health
    try:
        if new_name != old_name:
            feed_health.rename_feed(old_name, new_name)
        if re_enabled:
            feed_health.reset_feed(new_name)
    except Exception as e:
        log.warning("Synchronizace feed_health pro '%s' selhala: %s", new_name, e)

    return target, None


def auto_disable_feed(feed_name, feed_url=None):
    """Automaticky deaktivuje feed (volá feed_health po opakovaných selháních).

    Matchuje primárně podle URL (unikátní klíč), fallback podle jména
    (zpětná kompatibilita pro volající, kteří URL nepředají).
    """
    disabled_name = None
    with _feeds_lock():
        feeds = load_feeds()

        target = None
        if feed_url:
            for f in feeds:
                if f.get("url") == feed_url:
                    target = f
                    break
        if target is None:
            for f in feeds:
                if f.get("name") == feed_name:
                    target = f
                    break

        if target is None:
            return False

        if target.get("enabled", True):
            target["enabled"] = False
            target["auto_disabled"] = True
            if not save_feeds(feeds):
                return False
            disabled_name = target.get("name", feed_name)
            log.info("🚫 Feed '%s' automaticky deaktivován (opakovaná selhání)", disabled_name)

    if disabled_name:
        try:
            import telegram_alert
            telegram_alert.send_alert(
                f"⚠️ <b>GAMEfo RSS feed auto-deaktivován</b>\n\n"
                f"Feed <b>{telegram_alert.escape(disabled_name)}</b> selhal "
                f"{feed_health.MAX_CONSECUTIVE_FAILURES}× po sobě a byl automaticky vypnut.\n"
                f"Zkontroluj ho v dashboardu nebo počkej na týdenní self-healing sondu.",
                subject=f"GAMEfo: RSS feed {disabled_name} auto-deaktivován",
            )
        except Exception:
            pass
    return True


def delete_feed(feed_id):
    """Smaze feed. Vraci True/False."""
    with _feeds_lock():
        feeds = load_feeds()
        original_len = len(feeds)
        feeds = [f for f in feeds if f["id"] != feed_id]

        if len(feeds) == original_len:
            return False

        return save_feeds(feeds)


def probe_auto_disabled_feeds(force: bool = False) -> list:
    """Self-healing sonda pro `auto_disabled` feedy (max 1× za 7 dní, pokud není `force=True`).

    Zkusí bezpečně stáhnout a zparsovat každý auto-deaktivovaný feed. Pokud
    vrátí platné položky, znovu jej zapne a resetuje `feed_health`.
    Vrací seznam názvů obnovených feedů.
    """
    from database import get_db
    import feedparser
    import net_safety

    if not force:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'feeds_last_self_heal'"
            ).fetchone()
            if row and row["value"]:
                try:
                    last_dt = datetime.fromisoformat(row["value"])
                    if datetime.now() - last_dt < timedelta(days=_SELF_HEAL_INTERVAL_DAYS):
                        return []
                except ValueError:
                    pass
        finally:
            conn.close()

    feeds = load_feeds()
    candidates = [f for f in feeds if not f.get("enabled", True) and f.get("auto_disabled")]

    # Zapiš timestamp sondy i když jsou kandidáti prázdní / neúspěšní
    conn = get_db()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('feeds_last_self_heal', ?)",
            (datetime.now().isoformat(),),
        )
        conn.commit()
    finally:
        conn.close()

    if not candidates:
        return []

    revived = []
    for f in candidates:
        data, _, _, err = net_safety.stream_download(
            f["url"],
            max_bytes=5 * 1024 * 1024,
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0 (compatible; GamefoBot/1.0)"},
            allow_http=True,
        )
        if err or not data:
            log.info("Self-heal probe '%s': stále nedostupný (%s)", f["name"], err or "prázdná odpověď")
            continue
        parsed = feedparser.parse(data)
        if parsed.bozo and not parsed.entries:
            log.info("Self-heal probe '%s': neplatný RSS (%s)", f["name"], parsed.bozo_exception)
            continue
        if not parsed.entries:
            continue
        updated, upd_err = update_feed(f["id"], enabled=True)
        if updated and not upd_err:
            revived.append(f["name"])
            log.info("♻️ Self-heal: feed '%s' je zpět online (%d položek) — automaticky obnoven",
                     f["name"], len(parsed.entries))

    return revived
