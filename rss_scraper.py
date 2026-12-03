"""
RSS Scraper pro herní weby
Stahuje nejnovější články z RSS feedů — async interně, sync API zvenku.
"""

import asyncio
import html
import os
import re
from datetime import datetime
from typing import Dict, List, Tuple
from urllib.parse import urljoin, urlparse
import json
import csv

import aiohttp
import feedparser

import config
import feed_manager
import feed_health
import net_safety
from logger import setup_logger

log = setup_logger(__name__)

_HTML_TAG_RE = re.compile(r'<[^>]+>')
_MAX_FEED_BYTES = 5 * 1024 * 1024  # 5 MB
_MAX_RSS_CONTENT_CHARS = 4000


def _get_domain(url: str) -> str:
    """Extrahuje doménu z URL."""
    return urlparse(url).netloc


def _strip_html(text: str) -> str:
    """Odstraní HTML tagy a entity ze summary (včetně double-escaped HTML).

    Volá se PŘED ořezem na SUMMARY_MAX_LENGTH — jinak by limit vyplnily
    tagy místo obsahu a v každém Claude volání by se platilo za HTML balast.
    """
    if not text:
        return ''
    # Nejdřív unescape (chytí double-escaped &lt;p&gt;), pak strip tagů, pak finální unescape
    text = html.unescape(text)
    text = _HTML_TAG_RE.sub(' ', text)
    text = html.unescape(text)
    return ' '.join(text.split())


def _extract_entry_content(entry) -> str:
    """Vytáhne plnější text z RSS `content:encoded` (pokud ho feed posílá).

    Slouží jako legitimní záloha pro weby, které blokují přímé HTTP stažení
    článku (HTTP 403 u Pure Xbox / GameSpot), ale RSS feed doručí v pořádku.
    """
    blocks = entry.get('content')
    if isinstance(blocks, list) and blocks:
        parts = []
        for b in blocks:
            val = b.get('value') if isinstance(b, dict) else None
            if val:
                cleaned = _strip_html(val)
                if cleaned:
                    parts.append(cleaned)
        if parts:
            return '\n'.join(parts)[:_MAX_RSS_CONTENT_CHARS]
    return ''


async def _safe_fetch_bytes(session: aiohttp.ClientSession, url: str) -> bytes:
    """Stáhne RSS feed s kontrolou veřejných IP na každém redirectu a 5 MB limitem."""
    loop = asyncio.get_running_loop()
    current_url = url
    headers = {'User-Agent': 'Mozilla/5.0 (compatible; GamefoBot/1.0)'}

    for _ in range(net_safety.DEFAULT_MAX_REDIRECTS + 1):
        safe = await loop.run_in_executor(
            None, lambda u=current_url: net_safety.is_safe_external_url(u, allow_http=True)
        )
        if not safe:
            raise ValueError(f"Blocked unsafe feed URL: {current_url}")

        async with session.get(
            current_url,
            timeout=aiohttp.ClientTimeout(total=config.FEED_TIMEOUT),
            headers=headers,
            allow_redirects=False,
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get('Location')
                if not loc:
                    raise ValueError(f"HTTP {resp.status} without Location")
                current_url = urljoin(current_url, loc)
                continue

            if resp.status != 200:
                raise aiohttp.ClientResponseError(
                    resp.request_info, resp.history,
                    status=resp.status,
                    message=f"HTTP {resp.status}",
                    headers=resp.headers,
                )

            buf = bytearray()
            async for chunk in resp.content.iter_chunked(64 * 1024):
                buf.extend(chunk)
                if len(buf) > _MAX_FEED_BYTES:
                    raise ValueError(f"Feed exceeds {_MAX_FEED_BYTES} bytes")
            return bytes(buf)

    raise ValueError("Too many redirects")


async def _fetch_feed(
    session: aiohttp.ClientSession,
    feed_info: Dict,
    skip_urls: set,
    global_sem: asyncio.Semaphore,
    domain_sems: dict,
) -> Tuple[List[Dict], bool]:
    """Async stažení jednoho RSS feedu.

    Vrací (articles, success). SQLite zápisy feed-health se tady NEdělají —
    coroutine by blokovala event loop; health se zapisuje dávkově až po
    asyncio.gather.
    """
    feed_url = feed_info.get('url', '')
    feed_name = feed_info.get('name', 'Neznámý')
    if not feed_url:
        log.error("  Feed '%s' nemá URL", feed_name)
        return [], False

    domain = _get_domain(feed_url)
    if domain not in domain_sems:
        domain_sems[domain] = asyncio.Semaphore(config.MAX_CONCURRENT_PER_DOMAIN)

    articles = []
    skipped = 0

    async with global_sem:
        async with domain_sems[domain]:
            try:
                log.info("  Stahuji %s...", feed_name)
                content = await _safe_fetch_bytes(session, feed_url)

                # feedparser.parse() je CPU-bound — spustíme v executoru
                loop = asyncio.get_running_loop()
                feed = await loop.run_in_executor(None, feedparser.parse, content)

                if feed.bozo and not feed.entries:
                    log.warning("  Chyba při parsování %s: %s", feed_name, feed.bozo_exception)
                    return articles, False

                for entry in feed.entries[:config.MAX_ARTICLES_PER_SOURCE]:
                    link = (entry.get('link') or '').strip()
                    if not link:
                        continue
                    if link in skip_urls:
                        skipped += 1
                        continue

                    # Strip HTML PŘED ořezem — jinak limit vyplní tagy místo obsahu
                    raw_summary = _strip_html(entry.get('summary', ''))
                    summary = raw_summary
                    if len(summary) > config.SUMMARY_MAX_LENGTH:
                        summary = summary[:config.SUMMARY_MAX_LENGTH] + '...'

                    content_text = _extract_entry_content(entry) or raw_summary[:_MAX_RSS_CONTENT_CHARS]

                    articles.append({
                        'source': feed_name,
                        'language': feed_info.get('lang', 'en'),
                        'title': _strip_html(entry.get('title', '')) or 'Bez názvu',
                        'link': link,
                        'summary': summary,
                        'content_text': content_text,
                        'published': entry.get('published', ''),
                    })

                if skipped > 0:
                    log.info("  %s: %d nových (%d přeskočeno)", feed_name, len(articles), skipped)
                else:
                    log.info("  %s: %d článků", feed_name, len(articles))

                return articles, True

            except asyncio.TimeoutError:
                log.error("  Timeout při stahování %s (%ds)", feed_name, config.FEED_TIMEOUT)
                return articles, False
            except Exception as e:
                log.error("  Chyba při stahování %s: %s", feed_name, e)
                return articles, False


def _record_feed_health(feed_info: Dict, success: bool) -> None:
    """Zapíše výsledek stažení jednoho feedu do feed_health."""
    if success:
        feed_health.record_success(feed_info['name'])
        return

    exceeded = feed_health.record_failure(feed_info['name'])
    if exceeded:
        log.warning("  %s: %d+ po sobě jdoucích selhání -> auto-deaktivace",
                    feed_info['name'], feed_health.MAX_CONSECUTIVE_FAILURES)
        feed_manager.auto_disable_feed(feed_info['name'], feed_url=feed_info.get('url'))


async def _scrape_all_feeds_async(skip_urls: set = None) -> Tuple[List[Dict], List[Tuple[List[Dict], bool]]]:
    """Async stažení všech feedů paralelně. Vrací (feeds, results per feed)."""
    skip_urls = skip_urls or set()
    global_sem = asyncio.Semaphore(config.MAX_CONCURRENT_FEEDS)
    domain_sems = {}

    feeds = feed_manager.get_enabled_feeds()

    async with aiohttp.ClientSession() as session:
        tasks = [
            _fetch_feed(session, feed_info, skip_urls, global_sem, domain_sems)
            for feed_info in feeds
        ]
        raw_results = await asyncio.gather(*tasks, return_exceptions=True)

    results: List[Tuple[List[Dict], bool]] = []
    for feed_info, res in zip(feeds, raw_results):
        if isinstance(res, Exception):
            log.error("  Neočekávaná výjimka při stahování %s: %s", feed_info.get('name', '?'), res)
            results.append(([], False))
        else:
            results.append(res)

    return feeds, results


def scrape_rss_feed(feed_info: Dict, skip_urls: set = None) -> List[Dict]:
    """
    Stáhne články z jednoho RSS feedu (sync wrapper).

    Args:
        feed_info: Slovník s 'name', 'url', 'lang'
        skip_urls: Set URL adres k přeskočení (již zpracované)

    Returns:
        Seznam článků
    """
    skip_urls = skip_urls or set()

    async def _single():
        global_sem = asyncio.Semaphore(1)
        domain_sems = {}
        async with aiohttp.ClientSession() as session:
            return await _fetch_feed(session, feed_info, skip_urls, global_sem, domain_sems)

    articles, success = asyncio.run(_single())
    _record_feed_health(feed_info, success)
    return articles


def scrape_all_feeds(skip_urls: set = None) -> List[Dict]:
    """
    Stáhne články ze všech nakonfigurovaných RSS feedů (sync API).

    Args:
        skip_urls: Set URL adres k přeskočení (již zpracované)

    Returns:
        Seznam všech článků ze všech zdrojů
    """
    log.info("Stahuji články z herních webů...")

    feeds, results = asyncio.run(_scrape_all_feeds_async(skip_urls))

    # Dávkový zápis feed-health v jedné SQLite transakci (místo N× commit).
    all_articles = []
    health_batch = []
    feed_by_name = {}
    for feed_info, (articles, success) in zip(feeds, results):
        name = feed_info.get('name', 'Neznámý')
        health_batch.append((name, success))
        feed_by_name[name] = feed_info
        all_articles.extend(articles)

    if health_batch:
        exceeded_names = feed_health.record_batch(health_batch)
        for name in exceeded_names:
            log.warning("  %s: %d+ po sobě jdoucích selhání -> auto-deaktivace",
                        name, feed_health.MAX_CONSECUTIVE_FAILURES)
            feed_manager.auto_disable_feed(name, feed_url=feed_by_name[name].get('url'))

    log.info("Celkem staženo: %d nových článků", len(all_articles))
    return all_articles


def format_articles_for_analysis(articles: List[Dict]) -> str:
    """
    Naformátuje články pro Claude analýzu.

    Args:
        articles: Seznam článků

    Returns:
        Textový formát pro AI
    """
    formatted = []

    for i, article in enumerate(articles, 1):
        formatted.append(
            f"ČLÁNEK {i}:\n"
            f"Zdroj: {article['source']} ({article['language']})\n"
            f"Titulek: {article['title']}\n"
            f"Popis: {article['summary']}\n"
            f"Link: {article['link']}\n"
        )

    return "\n".join(formatted)


def save_articles_to_json(articles: List[Dict], run_dir: str = ".") -> str:
    """Uloží články do JSON souboru."""
    filename = os.path.join(run_dir, "articles.json")

    data = {
        "downloaded_at": datetime.now().isoformat(),
        "total_articles": len(articles),
        "sources": list(set(article['source'] for article in articles)),
        "articles": articles,
    }

    try:
        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        log.info("Články uloženy do: %s", filename)
        return filename

    except Exception as e:
        log.error("Chyba při ukládání článků: %s", e)
        return None


def save_articles_to_csv(articles: List[Dict], run_dir: str = ".") -> str:
    """Uloží články do CSV souboru."""
    filename = os.path.join(run_dir, "articles.csv")

    try:
        with open(filename, 'w', encoding='utf-8-sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(['Zdroj', 'Jazyk', 'Titulek', 'Popis', 'Link', 'Publikováno'])

            for article in articles:
                writer.writerow([
                    article['source'],
                    article['language'],
                    article['title'],
                    article['summary'],
                    article['link'],
                    article['published'],
                ])

        log.info("Články uloženy do: %s", filename)
        return filename

    except Exception as e:
        log.error("Chyba při ukládání CSV: %s", e)
        return None


if __name__ == "__main__":
    log.info("Test RSS scraperu")
    articles = scrape_all_feeds()

    if articles:
        log.info("Ukázka prvního článku:")
        log.info("   %s", articles[0]['title'])
        log.info("   Zdroj: %s", articles[0]['source'])
