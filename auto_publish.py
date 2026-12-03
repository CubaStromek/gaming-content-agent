"""
Auto Publish Pipeline
Automaticky stahne RSS, analyzuje, napise clanky a publikuje na GAMEfo.cz
Spousteno 3x denne pres launchd (8:00, 13:00, 19:00)
"""

import os
import re
import sys
import time
from datetime import datetime, timedelta

# Zajisti spravny working directory (dulezite pro launchd)
os.chdir(os.path.dirname(os.path.abspath(__file__)))

import config
import feed_manager
import rss_scraper
import claude_analyzer
import article_writer
import article_history
import file_manager
import wp_publisher
import publish_log
import publish_pipeline
import topic_dedup
import topic_relevance
import telegram_alert
from logger import setup_logger

log = setup_logger('auto_publish')

# Zpětně kompatibilní aliasy — logika žije v publish_pipeline (sdílená
# s manual_article.py).
_publish_lock = publish_pipeline.publish_lock
_extract_excerpt = publish_pipeline.extract_excerpt

# Jeden článek na běh; objem nese rozvrh v LaunchAgentu (com.gamefo.autopublish,
# od 19. 8. 2026 sloty 8/13/19), ne tahle konstanta.
MAX_TOPICS_PER_RUN = config._env_int("MAX_TOPICS_PER_RUN", 1, min_val=1)

# Min. délka RSS content_text pro použití jako záchranného zdroje při 403 (GameSpot / Pure Xbox)
_MIN_RSS_CONTENT_FALLBACK = 250

# Stop-slova při vyhledávání záložních URL v RSS
_FALLBACK_STOPWORDS = frozenset({
    'a', 'the', 'of', 'in', 'for', 'on', 'to', 'is', 'and', 'with', 'from', 'by', 'at', 'as',
    'pro', 'nový', 'nová', 'nové', 'že', 'se', 'na', 'je', 'z', 'do', 'od', 'při', 'za', 'po',
    'co', 'jak', 'bude', 'jsou', 'jako', 'ale', 'nebo', 'už', 'podle',
})

_LOG_ROTATE_MAX_BYTES = 5 * 1024 * 1024  # 5 MB


def _rotate_autopublish_log():
    """Jednoduchá rotace logs/autopublish.log při startu (launchd redirectuje stdout do souboru)."""
    log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs', 'autopublish.log')
    try:
        if os.path.isfile(log_path) and os.path.getsize(log_path) > _LOG_ROTATE_MAX_BYTES:
            # Záloha .1 (přepíše starou .1) a vyprázdnění aktuálního souboru
            # (truncation místo rename, protože launchd drží otevřený file descriptor).
            backup = log_path + '.1'
            with open(log_path, 'rb') as src, open(backup, 'wb') as dst:
                dst.write(src.read())
            with open(log_path, 'wb'):
                pass
            log.info("Zrotován %s → %s", log_path, backup)
    except OSError as e:
        log.warning("Rotace autopublish.log selhala: %s", e)


def _log_duplicate(dup, run_id):
    publish_log.log_decision({
        'action': 'skipped',
        'reason': 'duplicate_topic',
        'run_id': run_id,
        'topic': dup.get('topic', ''),
        'score': dup.get('virality_score', 0),
        'dedup_match': dup.get('_dedup_match'),
    })


def _log_non_gaming(topic, run_id):
    publish_log.log_decision({
        'action': 'skipped',
        'reason': 'non_gaming',
        'run_id': run_id,
        'topic': topic.get('topic', ''),
        'score': topic.get('virality_score', 0),
        'relevance_reason': topic.get('_relevance_reason', ''),
    })


def _pick_topics(articles, run_dir, run_id):
    """Etapa 1: Claude analýza → kandidáti po deduplikaci.

    Loguje do publish_log:
    - `proposed`: kompletní seznam témat, co Claude navrhl (decision-transparency)
    - `skipped` s reason=duplicate_topic: každé téma odfiltrované dedup, vč. detailu shody
    - `skipped` s reason=non_gaming: téma, které kontrola `topic_relevance` vyřadila jako neherní
    Vrací líný iterátor kandidátů v pořadí důležitosti (LLM dedup proběhne, až
    si o kandidáta smyčka v `run()` řekne), nebo None pokud nelze pokračovat.
    """
    articles_text = rss_scraper.format_articles_for_analysis(articles)

    # Retry strategie: pokud Claude API spadne, je obvykle dole desítky minut.
    # Krátké retry žere input tokeny na promptu bez šance uspět — proto raději
    # 30 min sleep a max 3 pokusy (=1h). Schválně dlouhé.
    MAX_ANALYSIS_RETRIES = 3
    RETRY_WAIT_MINUTES = 30
    analysis = None
    topics = None

    for attempt in range(1, MAX_ANALYSIS_RETRIES + 1):
        structured = claude_analyzer.analyze_articles_structured(articles_text, article_count=len(articles))
        if structured:
            analysis = structured["text"]
            topics = structured["topics"]
            log.info("Strukturovaná analýza: %d témat", len(topics))
            break

        log.info("Fallback na textovou analýzu + regex parsování")
        analysis = claude_analyzer.analyze_gaming_articles(articles_text)
        if analysis:
            topics = article_writer.parse_topics_from_report(analysis)
            break

        if attempt < MAX_ANALYSIS_RETRIES:
            log.warning("⏳ Claude API nedostupná (pokus %d/%d). Čekám %d minut před dalším pokusem...",
                        attempt, MAX_ANALYSIS_RETRIES, RETRY_WAIT_MINUTES)
            time.sleep(RETRY_WAIT_MINUTES * 60)
        else:
            log.error("❌ Claude analýza selhala po %d pokusech. Končím.", MAX_ANALYSIS_RETRIES)
            return None

    file_manager.save_report(analysis, claude_analyzer.extract_key_insights(articles), run_dir, articles)

    if not topics:
        log.error("Zadna temata k publikaci")
        return None

    log.info("Nalezeno %d temat", len(topics))

    # Decision transparency: zaloguj VŠECHNA navržená témata, než cokoli skipneme.
    publish_log.log_decision({
        'action': 'proposed',
        'run_id': run_id,
        'rss_articles_count': len(articles),
        'topics': [
            {
                'topic': t.get('topic', ''),
                'title': t.get('title', ''),
                'virality_score': t.get('virality_score', 0),
                'status_tag': t.get('status_tag', ''),
                'game_name': t.get('game_name', ''),
                'sources_count': len(t.get('sources', [])),
            }
            for t in topics
        ],
    })

    topics, dup_topics = topic_dedup.filter_duplicate_topics(topics)
    for dup in dup_topics:
        _log_duplicate(dup, run_id)

    if not topics:
        log.info("Všechna témata jsou duplicitní. Končím.")
        return None

    log.info("Po lexikální deduplikaci: %d kandidátů", len(topics))
    gaming = topic_relevance.iter_gaming_topics(
        topics, on_rejected=lambda t: _log_non_gaming(t, run_id))
    return topic_dedup.iter_llm_unique_topics(
        gaming, on_duplicate=lambda dup: _log_duplicate(dup, run_id))


def _norm_url(url: str) -> str:
    return (url or '').strip().rstrip('/')


def _collect_source_texts(topic, articles):
    """Stáhne plné texty zdrojů (max 3 + fallback z RSS + RSS content_text fallback).

    Bezpečnost: pokud `articles` obsahuje URL z RSS, dovolíme primárně jen URL
    skutečně přítomné v `articles` (obrana proti prompt-injection URL od LLM).

    Vrací (texts, valid_urls, failed_sources).
    """
    topic_name = topic.get('topic', 'Neznámé')
    raw_sources = topic.get('sources', []) or []

    # Mapa RSS článků podle normalizované URL (allowlist + RSS content_text fallback)
    articles_by_norm = {}
    for art in (articles or []):
        link = (art.get('link') or '').strip()
        if link:
            articles_by_norm[_norm_url(link)] = art

    if articles_by_norm:
        source_urls_in = []
        for u in raw_sources:
            u_clean = (u or '').strip()
            if _norm_url(u_clean) in articles_by_norm:
                source_urls_in.append(u_clean)
            elif u_clean:
                log.warning("Přeskakuji zdroj mimo RSS allowlist (možný halucinovaný/injected odkaz): %s",
                            u_clean[:100])
    else:
        source_urls_in = [u.strip() for u in raw_sources if (u or '').strip()]

    source_texts = []
    valid_source_urls = []
    failed_sources = []
    video_ids = topic['source_video_ids'] = []

    primary_urls = source_urls_in[:3]
    for url in primary_urls:
        text = article_writer.scrape_full_article(url, video_ids)
        if not text.startswith('[Chyba'):
            source_texts.append(text)
            valid_source_urls.append(url)
        else:
            log.warning("Zdroj nedostupný, nebude v odkazech: %s", url[:80])
            failed_sources.append({'url': url, 'reason': text[:120]})

    if source_texts:
        return source_texts, valid_source_urls, failed_sources

    log.warning("Všechny zdroje selhaly pro '%s', hledám alternativní URL z RSS...", topic_name)
    raw_tokens = re.findall(r'\w+', topic_name.lower())
    topic_keywords = {w for w in raw_tokens if len(w) >= 2 and w not in _FALLBACK_STOPWORDS}

    # Zdroj tématu je v RSS taky, takže by se jako „alternativa" našel znovu —
    # a hned zase selhal (typicky 403 u GameSpotu). Deduplikace přes seen_urls.
    seen_urls = {_norm_url(u) for u in primary_urls}
    fallback_urls = []
    if topic_keywords:
        min_matches = min(2, len(topic_keywords))
        for art in (articles or []):
            link = (art.get('link') or '').strip()
            norm_link = _norm_url(link)
            if not link or norm_link in seen_urls:
                continue
            art_text = f"{art.get('title', '')} {art.get('summary', '')}".lower()
            matches = sum(1 for kw in topic_keywords if kw in art_text)
            if matches >= min_matches:
                seen_urls.add(norm_link)
                fallback_urls.append(link)

    if not fallback_urls:
        log.info("Žádná další URL k tématu v RSS")
    else:
        log.info("Nalezeno %d alternativních URL, zkouším stáhnout...", len(fallback_urls))
        for url in fallback_urls[:5]:
            text = article_writer.scrape_full_article(url, video_ids)
            if not text.startswith('[Chyba'):
                source_texts.append(text)
                valid_source_urls.append(url)
                log.info("Fallback zdroj OK: %s", url[:80])
                if len(source_texts) >= 2:
                    break
            else:
                log.warning("Fallback zdroj nedostupný: %s", url[:80])
                failed_sources.append({'url': url, 'reason': text[:120], 'fallback': True})

    if source_texts:
        return source_texts, valid_source_urls, failed_sources

    # Poslední záchrana: plný/rozšířený RSS content_text (zachraňuje GameSpot / Pure Xbox 403)
    for url in primary_urls + fallback_urls[:3]:
        art = articles_by_norm.get(_norm_url(url))
        if not art:
            continue
        rss_body = (art.get('content_text') or '').strip()
        if len(rss_body) >= _MIN_RSS_CONTENT_FALLBACK:
            title_hdr = (art.get('title') or '').strip()
            formatted = f"{title_hdr}\n\n{rss_body}" if title_hdr else rss_body
            source_texts.append(formatted)
            valid_source_urls.append(url)
            log.info("Záchranný RSS content_text použit (%d znaků) pro: %s",
                     len(rss_body), url[:80])
            if len(source_texts) >= 2:
                break

    return source_texts, valid_source_urls, failed_sources


def _parse_run_id_dt(run_id: str):
    """Převede run_id 'YYYYMMDD_HHMMSS' na datetime, nebo None."""
    try:
        return datetime.strptime(run_id, '%Y%m%d_%H%M%S')
    except (TypeError, ValueError):
        return None


def _has_previous_empty_run(current_run_id: str) -> bool:
    """True pokud bezprostředně předchozí dokončený běh (< 18 h před current_run_id)
    také nic nepublikoval (published == 0 a aborted == 0)."""
    cur_dt = _parse_run_id_dt(current_run_id)
    if cur_dt is None:
        return False
    try:
        recent = publish_log.query_recent_runs(limit=5)
    except Exception:
        return False

    for r in recent:
        rid = r.get('run_id') or ''
        if not rid or rid >= current_run_id:
            continue
        prev_dt = _parse_run_id_dt(rid)
        if prev_dt is None:
            continue
        if cur_dt - prev_dt > timedelta(hours=18):
            return False
        # Našli jsme bezprostředně předchozí běh v posledních 18 h
        return (r.get('published', 0) == 0 and r.get('aborted', 0) == 0)
    return False


def run():
    """Hlavni pipeline: RSS -> analyza -> clanky -> publish."""
    start_time = datetime.now()
    log.info("=" * 60)
    log.info("AUTO PUBLISH - %s", start_time.strftime('%d.%m.%Y %H:%M'))
    log.info("=" * 60)

    # 1. Validace
    if not config.validate_config():
        log.error("Chybi konfigurace (CLAUDE_API_KEY)")
        return

    if not config.is_wp_configured():
        log.error("WordPress neni nakonfigurovan (WP_URL, WP_USER, WP_APP_PASSWORD)")
        return

    # 2. Nacteni historie a stahnuti novych clanku (bez vytvareni prazdne output slozky)
    history = article_history.load_history()
    processed_urls = article_history.get_processed_urls(history)

    articles = rss_scraper.scrape_all_feeds(skip_urls=processed_urls)
    if not articles:
        log.info("Zadne nove clanky k analyze. Koncim.")
        return

    # 3. Vytvoreni output slozky az kdyz mame nove clanky
    run_dir = file_manager.create_run_directory()
    run_id = os.path.basename(run_dir.rstrip(os.sep))
    log.info("Output: %s (run_id=%s)", run_dir, run_id)

    log.info("Stazeno %d novych clanku", len(articles))
    rss_scraper.save_articles_to_json(articles, run_dir)

    # Rané pre-flight gate: když je WP dole už teď, nemá smysl ani platit za
    # Claude analýzu (Haiku). Zastav před jakoukoliv útratou. Záruka: WP dole =>
    # nulová útrata za API. (Scraping je zdarma; per-téma gate níž řeší mid-run pád.)
    if not wp_publisher.check_wp_available():
        log.error("WP nedostupný před analýzou — končím běh (nulová útrata za API).")
        publish_log.log_decision({
            'action': 'aborted',
            'reason': 'wp_unavailable_pre_analysis',
            'run_id': run_id,
        })
        telegram_alert.send_alert(
            "⚠️ <b>GAMEfo autopublish ZASTAVEN</b>\n\n"
            "WordPress (gamefo.cz) je nedostupný — běh ukončen ještě před analýzou, "
            "žádná útrata za API.\n\n"
            "🔧 Nejpravděpodobnější příčina: <b>spadlá NordVPN</b> "
            "(Starlink IP na Webglobe blacklistu).\n"
            "➡️ Zapni VPN; další běh proběhne v plánovaný čas."
        )
        return

    # 4. Etapa „pick_topics": Claude analýza + dedup
    candidates = _pick_topics(articles, run_dir, run_id)
    if candidates is None:
        return

    # 5. Etapa „produce_articles + publish_and_promote": kandidáty brát po pořadí,
    # dokud se nevyčerpá limit placených generování. Další kandidát se vytáhne
    # (a teprve pak LLM-dedupuje) jen tehdy, když na něj limit ještě zbývá.
    candidates = iter(candidates)
    tried_count = 0
    generated_count = 0
    published_count = 0
    aborted_mid_run = False
    while generated_count < MAX_TOPICS_PER_RUN:
        topic = next(candidates, None)
        if topic is None:
            break
        tried_count += 1
        topic_name = topic.get('topic', 'Neznámé')
        title = topic.get('title', topic_name)
        virality = topic.get('virality_score', 0)

        log.info("-" * 40)
        log.info("KANDIDÁT %d: %s (viralita: %d)", tried_count, topic_name, virality)

        source_texts, source_urls, failed_sources = _collect_source_texts(topic, articles)

        if not source_texts:
            log.warning("Zadne zdrojove texty pro '%s' (ani po fallbacku), zkousim dalsiho kandidata",
                        topic_name)
            publish_log.log_decision({
                'action': 'skipped',
                'reason': 'no_source_texts',
                'run_id': run_id,
                'topic': topic_name,
                'score': virality,
                'failed_sources': failed_sources,
            })
            continue

        # Pre-flight: WP musí být dostupný PŘED drahým generováním.
        if not wp_publisher.check_wp_available():
            log.error(
                "WP nedostupný PŘED generováním — zastavuji běh (prevence placeného "
                "generování do koše). Pravděpodobně spadlá VPN / Webglobe blacklist."
            )
            publish_log.log_decision({
                'action': 'aborted',
                'reason': 'wp_unavailable_preflight',
                'run_id': run_id,
                'topic': topic_name,
                'score': virality,
            })
            telegram_alert.send_alert(
                "⚠️ <b>GAMEfo autopublish ZASTAVEN</b>\n\n"
                "WordPress (gamefo.cz) je nedostupný — běh zastaven PŘED generováním, "
                "aby se neplatilo za nepublikovatelné články.\n\n"
                "🔧 Nejpravděpodobnější příčina: <b>spadlá NordVPN</b> "
                "(Starlink IP je na Webglobe blacklistu).\n"
                "➡️ Zapni VPN; další běh proběhne v plánovaný čas."
            )
            aborted_mid_run = True
            break

        # Generovani clanku (CZ + EN) — od teď placené, počítá se do limitu běhu
        generated_count += 1
        log.info("Generuji clanek...")
        article = article_writer.write_article(topic, source_texts)
        if 'error' in article:
            log.error("Chyba pri generovani: %s", article['error'])
            publish_log.log_decision({
                'action': 'skipped',
                'reason': 'write_error',
                'run_id': run_id,
                'topic': topic_name,
                'score': virality,
                'error': article['error'],
                'failed_sources': failed_sources,
            })
            if published_count == 0:
                aborted_mid_run = True
                break
            continue

        # Pouzij opraveny titulek pokud existuje
        if article.get('corrected_title'):
            title = article['corrected_title']
            log.info("Titulek opraven na: %s", title)

        log.info("Clanek vygenerovan (%s)", article.get('cost', '?'))

        # Rychlý test dostupnosti WP před jakýmkoliv odesíláním.
        if not wp_publisher.check_wp_available():
            log.error("WP nedostupný PO generování — zastavuji běh, článek '%s' "
                      "se zkusí v dalším slotu (prevence Fail2Ban)", topic_name)
            publish_log.log_decision({
                'action': 'aborted',
                'reason': 'wp_unavailable',
                'run_id': run_id,
                'topic': topic_name,
                'score': virality,
            })
            safe_topic = telegram_alert.escape(topic_name)
            telegram_alert.send_alert(
                "⚠️ <b>GAMEfo autopublish ZASTAVEN</b>\n\n"
                "WordPress (gamefo.cz) přestal odpovídat <b>až po vygenerování</b> "
                f"článku „{safe_topic}“ — zaplacené generování přišlo vniveč.\n\n"
                "🔧 Nejpravděpodobnější příčina: <b>spadlá NordVPN</b> "
                "(Starlink IP na Webglobe blacklistu).\n"
                "➡️ Zapni VPN; téma se zkusí znovu v dalším slotu."
            )
            aborted_mid_run = True
            break

        # Sdílená publish pipeline: YouTube embed, featured image, WP CZ+EN,
        # FB obrázky, social media, publish_log
        result, publish_err = publish_pipeline.publish_article(
            topic=topic,
            article=article,
            title=title,
            run_id=run_id,
            source='auto',
            source_urls=source_urls,
            extra_log={'failed_sources': failed_sources},
        )

        if publish_err:
            log.error("CZ publish selhal: %s", publish_err)
            publish_log.log_decision({
                'action': 'skipped',
                'reason': 'wp_error_cs',
                'run_id': run_id,
                'topic': topic_name,
                'score': virality,
                'error': publish_err,
            })
            safe_topic = telegram_alert.escape(topic_name)
            safe_err = telegram_alert.escape(str(publish_err)[:200])
            telegram_alert.send_alert(
                "⚠️ <b>GAMEfo autopublish: CZ publish selhal</b>\n\n"
                f"Článek „{safe_topic}“ se nepodařilo nahrát na WordPress:\n"
                f"<code>{safe_err}</code>\n\n"
                "➡️ Historie nebyla spálena; téma se zkusí znovu v dalším slotu."
            )
            aborted_mid_run = True
            break

        published_count += 1

    # 8. Aktualizace historie — POUZE pokud běh nebyl přerušen výpadkem WP / API / publishe.
    if aborted_mid_run:
        log.warning("Běh přerušen chybou — historie se neukládá, "
                    "témata se zkusí znovu v dalším slotu.")
    else:
        history = article_history.mark_as_processed(articles, history)
        history = article_history.cleanup_old_entries(history)
        article_history.save_history(history)

    # 9. Shrnutí + detekce 2 po sobě jdoucích prázdných běhů
    elapsed = (datetime.now() - start_time).total_seconds()
    log.info("=" * 60)
    if generated_count == 0 and not aborted_mid_run:
        log.warning("Nic k napsání — kandidáti byli duplicitní nebo bez stažitelných zdrojů "
                    "(zdroje zkoušeny u %d)", tried_count)
    if published_count == 0 and not aborted_mid_run and _has_previous_empty_run(run_id):
        log.warning("2 po sobě jdoucí běhy nepublikovaly žádný článek — posílám alert")
        telegram_alert.send_alert(
            "⚠️ <b>GAMEfo autopublish: 2 běhy za sebou bez publikace</b>\n\n"
            f"Běh <code>{telegram_alert.escape(run_id)}</code> i předchozí slot "
            f"skončily s 0 publikovanými články (vyzkoušeno kandidátů: {tried_count}).\n"
            "➡️ Zkontroluj RSS zdroje, blokované domény (403) nebo dedup v dashboardu."
        )
    log.info("HOTOVO! Publikovano %d/%d clanku za %.0f sekund (vyzkouseno kandidatu: %d)",
             published_count, MAX_TOPICS_PER_RUN, elapsed, tried_count)
    log.info("=" * 60)


if __name__ == '__main__':
    try:
        _rotate_autopublish_log()
        file_manager.cleanup_old_outputs(config.OUTPUT_RETENTION_DAYS)
        feed_manager.probe_auto_disabled_feeds()
        with _publish_lock():
            run()
    except KeyboardInterrupt:
        log.warning("Preruseno uzivatelem")
        sys.exit(0)
    except SystemExit:
        raise
    except Exception:
        log.exception("Neocekavana chyba")
        sys.exit(1)
