"""Regresní testy pro opravy a vylepšení z code review (v1.2)."""

import io
import json
import logging
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

import article_cleanup
import article_postprocess
import auto_publish
import backfill_featured
import brand_logos
import config
import database
import feed_health
import feed_manager
import internal_linking
import llm_params
import logger as logger_module
import net_safety
import publish_log
import publish_pipeline
import short_news_format
import social_poster
import youtube_embed


# ── 1. net_safety (SSRF, CGNAT, IPv4-mapped IPv6, redirects, magic bytes) ────

class TestNetSafety:
    @pytest.mark.parametrize('ip_str', [
        '127.0.0.1', '10.0.0.1', '172.16.0.1', '192.168.1.1',
        '169.254.169.254', '100.64.0.1', '100.127.255.254',  # CGNAT
        '::1', 'fe80::1', '::ffff:127.0.0.1', '::ffff:100.64.0.1',
    ])
    def test_blocks_non_public_ips(self, ip_str):
        assert net_safety.is_public_ip(ip_str) is False

    @pytest.mark.parametrize('ip_str', ['1.1.1.1', '8.8.8.8', '93.184.216.34', '2606:4700:4700::1111'])
    def test_allows_public_ips(self, ip_str):
        assert net_safety.is_public_ip(ip_str) is True

    def test_rejects_bad_schemes_and_cgnat_dns(self, monkeypatch):
        assert net_safety.is_safe_external_url('file:///etc/passwd') is False
        assert net_safety.is_safe_external_url('http://example.com', allow_http=False) is False
        monkeypatch.setattr(net_safety.socket, 'getaddrinfo',
                            lambda host, port: [(2, 1, 6, '', ('100.64.10.20', 0))])
        assert net_safety.is_safe_external_url('https://cgnat.example') is False

    def test_stream_download_blocks_private_redirect(self, monkeypatch):
        def fake_getaddrinfo(host, port, *a, **kw):
            ip = '127.0.0.1' if host == 'evil-internal' else '93.184.216.34'
            return [(2, 1, 6, '', (ip, 0))]

        class FakeResp:
            status_code = 302
            headers = {'Location': 'http://evil-internal/admin'}
            def __enter__(self): return self
            def __exit__(self, *a): return False

        monkeypatch.setattr(net_safety.socket, 'getaddrinfo', fake_getaddrinfo)
        data, ctype, final_url, err = net_safety.stream_download(
            'https://public.example/img.jpg',
            max_bytes=1024,
            http_get=lambda *a, **kw: FakeResp(),
        )
        assert data is None
        assert err and ('blocked' in err.lower() or 'private' in err.lower() or 'unsafe' in err.lower())

    def test_detect_image_mime(self):
        assert net_safety.detect_image_mime(b'\xff\xd8\xff\xe0rest') == 'image/jpeg'
        assert net_safety.detect_image_mime(b'\x89PNG\r\n\x1a\nrest') == 'image/png'
        assert net_safety.detect_image_mime(b'GIF89arest') == 'image/gif'
        assert net_safety.detect_image_mime(b'RIFF\x00\x00\x00\x00WEBP') == 'image/webp'
        assert net_safety.detect_image_mime(b'<html><script>alert(1)</script></html>') is None


# ── 2. logger secret masking ─────────────────────────────────────────────────

class TestLoggerMaskingV12:
    def _capture(self, msg):
        lg = logging.getLogger(f'test-mask-v12-{id(msg)}')
        lg.handlers.clear()
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        h.setFormatter(logger_module.SanitizingFormatter('%(message)s'))
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
        lg.propagate = False
        lg.info(msg)
        return buf.getvalue()

    def test_masks_json_tokens_wp_passwords_and_base64_bearer(self):
        secret_meta = 'EAA' + 'AbCdEf1234567890XyZ123456'
        wp_pw = 'abcd efgh ijkl mnop qrst uvwx'
        out = self._capture(
            f'{{"access_token": "{secret_meta}", "api_key": "secret12345"}} '
            f'Authorization: Bearer abc+def/ghi== app_password={wp_pw}'
        )
        assert secret_meta not in out
        assert 'secret12345' not in out
        assert 'abc+def/ghi==' not in out
        assert wp_pw not in out


# ── 3. llm_params centralized pricing ────────────────────────────────────────

class TestLlmPricing:
    def test_estimate_cost_models(self):
        usage = MagicMock(input_tokens=1_000_000, output_tokens=1_000_000,
                          cache_read_input_tokens=0, cache_creation_input_tokens=0)
        haiku5, _, _ = llm_params.estimate_cost(usage, 'claude-haiku-5-5')
        opus5, _, _ = llm_params.estimate_cost(usage, 'claude-opus-5')
        sonnet, _, _ = llm_params.estimate_cost(usage, 'claude-sonnet-4-6')
        assert haiku5 == pytest.approx(0.60)
        assert opus5 == pytest.approx(30.0)
        assert sonnet == pytest.approx(18.0)

    def test_estimate_cost_5_x_models(self):
        usage = MagicMock(input_tokens=1_000_000, output_tokens=1_000_000,
                          cache_read_input_tokens=1_000_000, cache_creation_input_tokens=1_000_000)
        opus55, _, _ = llm_params.estimate_cost(usage, 'claude-opus-5-5')
        sonnet55, _, _ = llm_params.estimate_cost(usage, 'claude-sonnet-5-5')
        assert opus55 == pytest.approx(4.0 + 20.0 + 0.20 + 5.0)
        assert sonnet55 == pytest.approx(2.0 + 10.0 + 0.10 + 2.50)
        assert llm_params.is_modern('claude-opus-5-5')
        assert llm_params.is_modern('claude-sonnet-5-5')
        opus56, _, _ = llm_params.estimate_cost(usage, 'claude-opus-5-6')
        sonnet56, _, _ = llm_params.estimate_cost(usage, 'claude-sonnet-5-6')
        assert opus56 == pytest.approx(opus55)
        assert sonnet56 == pytest.approx(sonnet55)
        assert llm_params.is_modern('claude-opus-5-6')
        assert llm_params.is_modern('claude-sonnet-5-6')


# ── 4. article_postprocess (embed, stack, idempotence, QA) ──────────────────

class TestArticlePostprocessV12:
    def test_embed_void_tag_does_not_swallow_following_paragraphs(self):
        html = '<p>Úvod</p><embed src="x.swf"><p>Zůstane tady</p>'
        cleaned = article_postprocess.sanitize_article_html(html)
        assert '<embed' not in cleaned
        assert '<p>Zůstane tady</p>' in cleaned

    def test_build_sources_html_drops_javascript_urls(self):
        out = article_postprocess.build_sources_html([
            'javascript:alert(1)',
            'https://www.ign.com/articles/test',
        ], lang='cs')
        assert 'javascript:' not in out
        assert 'https://www.ign.com/articles/test' in out

    def test_quote_and_separators_are_idempotent(self):
        html = '<p>Perex</p><h2>Sekce 1</h2><p>Text</p><h2>Sekce 2</h2><p>Více</p>'
        once = article_postprocess.insert_separators_before_h2(
            article_postprocess.make_first_paragraph_quote(html)
        )
        twice = article_postprocess.insert_separators_before_h2(
            article_postprocess.make_first_paragraph_quote(once)
        )
        assert once == twice
        assert twice.count('<blockquote') == 1
        assert twice.count('<hr') == 1

    def test_qa_fixes_cyrillic_homoglyphs_and_clamps_meta(self):
        # 'а' a 'е' v Sаmsung Gаmеs jsou cyrilice U+0430 / U+0435
        fixed, count = article_postprocess.fix_cyrillic_homoglyphs('S\u0430msung G\u0430m\u0435s')
        assert fixed == 'Samsung Games'
        assert count == 2

        long_meta = ' '.join(['Herní'] * 40)
        clamped = article_postprocess.clamp_meta_description(long_meta, max_len=160)
        assert len(clamped) <= 160
        assert clamped.endswith('…')

        article = {
            'cs': '<p>S\u0430msung ukázal nový monitor.</p><p>META_DESCRIPTION_CS: uniklo do textu</p>',
            'en': '<p>Samsung revealed a new monitor.</p>',
            'meta_description_cs': long_meta,
            'meta_description_en': long_meta,
        }
        article_postprocess.run_article_qa(article)
        assert 'Samsung' in article['cs']
        assert 'META_DESCRIPTION_CS' not in article['cs']
        assert len(article['meta_description_cs']) <= 160


# ── 5. short_news_format typography & URL preservation ───────────────────────

class TestShortNewsFormatV12:
    def test_preserves_english_apostrophe_in_czech_text(self):
        out = short_news_format.format_czech_typography(
            "Baldur’s Gate 3 a ‘vnitřní citát’ vyjdou v létě."
        )
        assert 'Baldur’s Gate 3' in out  # žádná nbsp po ’s
        assert '‚vnitřní citát‘' in out
        assert 'v\u00a0létě' in out

    def test_keeps_store_domain_slash_word_but_strips_deep_url(self):
        html = '<p>Hra vyjde na GOG.com/Steamu. Video na example.games/videos/trailer-1 bylo staženo.</p>'
        out = short_news_format.format_short_news_html(html, lang='cs')
        assert 'GOG.com/Steamu' in out
        assert 'example.games/videos/trailer-1' not in out

    def test_flattens_li_p_nesting(self):
        html = '<ul><li><p>První bod</p></li><li><p>Druhý bod</p></li></ul>'
        out = short_news_format.format_short_news_html(html, lang='cs')
        assert '<li><p>' not in out
        assert '<p>První bod</p>' in out
        assert '<p>Druhý bod</p>' in out


# ── 6. brand_logos strict matching ───────────────────────────────────────────

class TestBrandLogosV12:
    @pytest.mark.parametrize('name', ['Pokémon Red', 'Pokémon X', 'Nintendo Switch Sports', 'Sonic X Shadow'])
    def test_game_titles_are_not_brand_only(self, name):
        assert brand_logos.resolve_brand_logo_strict(name) is None

    @pytest.mark.parametrize('name', ['Xbox Series X', 'Nintendo Switch 2', 'PlayStation 5 Pro', 'Steam Deck'])
    def test_real_hardware_brands_match_strict(self, name):
        assert brand_logos.resolve_brand_logo_strict(name) is not None


# ── 7. youtube_embed Gutenberg-safe insertion (C3) ───────────────────────────

class TestYoutubeEmbedV12:
    def test_never_splits_inside_gutenberg_block(self):
        content = (
            '<!-- wp:paragraph -->\n<p>První odstavec.</p>\n<!-- /wp:paragraph -->\n\n'
            '<!-- wp:heading -->\n<h2>Druhá sekce</h2>\n<!-- /wp:heading -->\n\n'
            '<!-- wp:paragraph -->\n<p>Druhý odstavec.</p>\n<!-- /wp:paragraph -->'
        )
        out = youtube_embed.force_embed_youtube(content, 'dQw4w9WgXcQ', lang='cs')
        # Embed blok nesmí být uvnitř wp:heading ani wp:paragraph
        assert '<!-- wp:heading -->\n<h2>Druhá sekce</h2>\n<!-- /wp:heading -->' in out
        assert '<!-- wp:paragraph -->\n<p>První odstavec.</p>\n<!-- /wp:paragraph -->' in out
        assert '<!-- wp:embed ' in out


# ── 8. internal_linking (skip figure/code, alt escaping, lang filter) ────────

class TestInternalLinkingV12:
    def test_skips_figure_code_and_html_comments(self):
        html = (
            '<!-- Elden Ring comment -->'
            '<figure><figcaption>Elden Ring screenshot</figcaption></figure>'
            '<code>Elden Ring</code>'
            '<p>Hra Elden Ring dostala DLC.</p>'
        )
        out, ok = internal_linking._replace_first_outside_tags(
            html, 'Elden Ring', '<a href="https://gamefo.cz/elden-ring/">{MATCH}</a>'
        )
        assert ok is True
        assert '<!-- Elden Ring comment -->' in out
        assert '<figcaption>Elden Ring screenshot</figcaption>' in out
        assert '<code>Elden Ring</code>' in out
        assert '<p>Hra <a href="https://gamefo.cz/elden-ring/">Elden Ring</a> dostala DLC.</p>' in out

    def test_related_section_no_double_escape_alt(self):
        posts = [{
            'title': 'D&amp;D: Baldur&#8217;s Gate',
            'url': 'https://gamefo.cz/bg3/',
            'thumbnail': 'https://gamefo.cz/img.jpg',
        }]
        out = internal_linking.build_related_section(posts, lang='cs')
        assert '&amp;amp;' not in out
        assert 'D&amp;D' in out

    def test_get_tag_details_prefers_language_slug(self, monkeypatch):
        resp = MagicMock(status_code=200)
        resp.json.return_value = [
            {'id': 1, 'name': 'GTA 6', 'slug': 'gta-6', 'link': 'https://gamefo.cz/tag/gta-6/'},
            {'id': 2, 'name': 'GTA 6', 'slug': 'gta-6-en', 'link': 'https://gamefo.cz/en/tag/gta-6-en/'},
        ]
        monkeypatch.setattr(internal_linking.requests, 'get', lambda *a, **kw: resp)
        assert internal_linking.get_tag_details('GTA 6', lang='en')['id'] == 2
        assert internal_linking.get_tag_details('GTA 6', lang='cs')['id'] == 1


# ── 9. social_poster (X 280 weighted limit + dry-run no DB writes) ───────────

class TestSocialPosterV12:
    def test_x_weighted_length_never_exceeds_280(self):
        long_title = 'Velmi dlouhý titulek o nové AAA hře ' * 8
        long_excerpt = 'Detailní perex s mnoha slovy a emojis 🔥🎮 ' * 12
        text = social_poster._build_post_text(
            long_title, long_excerpt, 'https://gamefo.cz/x', ['#Gaming', '#GAMEfo'],
            max_len=280, include_url=False,
        )
        assert social_poster._x_weighted_len(text) <= 280

    def test_dry_run_writes_nothing_to_db(self, tmp_path, monkeypatch):
        db_path = str(tmp_path / 'social.db')
        database.init_db(db_path)
        monkeypatch.setattr(database, 'DB_PATH', db_path)
        monkeypatch.setattr(config, 'SOCIAL_DRY_RUN', True)
        monkeypatch.setattr(social_poster, 'get_current_slot', lambda: 'morning')

        res = social_poster.post_to_all(
            title='Test článek', excerpt='Krátký perex', image_path=None,
            url='https://gamefo.cz/test', hashtags=['#GAMEfo'],
        )
        assert res['twitter']['id'] == 'dry-run'

        conn = database.get_db(db_path)
        count = conn.execute('SELECT COUNT(*) FROM social_posts').fetchone()[0]
        conn.close()
        assert count == 0

    def test_retry_only_on_transient_errors(self):
        assert social_poster._is_retryable_social_error('ConnectionResetError: reset') is True
        assert social_poster._is_retryable_social_error('Facebook API 503: unavailable') is True
        assert social_poster._is_retryable_social_error('Facebook API 403: forbidden') is False
        assert social_poster._is_retryable_social_error('Read timed out') is False


# ── 10. publish_pipeline (focus keyword + dry-run skips FB PNGs) ─────────────

class TestPublishPipelineV12:
    def test_smart_focus_keyword_preserves_full_game_name_and_numeral(self):
        assert publish_pipeline.resolve_focus_keyword('The Legend of Zelda', '', '') == 'The Legend of Zelda'
        assert publish_pipeline.resolve_focus_keyword('Resident Evil 9', '', '') == 'Resident Evil 9'
        assert publish_pipeline.resolve_focus_keyword('GTA 6', '', '') == 'GTA 6'

    def test_dry_run_skips_fb_png_generation(self, monkeypatch):
        called = []
        monkeypatch.setattr(config, 'SOCIAL_DRY_RUN', True)
        monkeypatch.setattr(publish_pipeline, 'generate_fb_post', lambda **kw: called.append(kw))
        cs, en = publish_pipeline.generate_fb_images('/tmp/x.jpg', 'T', 'TE', 'news', 'game', has_en=True)
        assert (cs, en) == (None, None)
        assert called == []


# ── 11. auto_publish (SSRF allowlist, RSS content_text 403 fallback, 2 empty runs)

class TestAutoPublishV12:
    def test_collect_sources_blocks_unlisted_url_and_uses_rss_fallback(self, monkeypatch):
        gs_url = 'https://www.gamespot.com/articles/exclusive-news/'
        injected_url = 'http://169.254.169.254/latest/meta-data/'
        rss_body = 'Podrobný herní obsah z RSS feedu o chystaném updatu hry. ' * 8
        articles = [{'title': 'Exclusive News', 'link': gs_url, 'summary': 'short', 'content_text': rss_body}]
        scraped = []

        def fake_scrape(url, vids):
            scraped.append(url)
            return '[Chyba: 403 Forbidden]'

        monkeypatch.setattr(auto_publish.article_writer, 'scrape_full_article', fake_scrape)
        topic = {'topic': 'Exclusive News', 'sources': [injected_url, gs_url]}
        texts, urls, failed = auto_publish._collect_source_texts(topic, articles)

        assert injected_url not in scraped
        assert urls == [gs_url]
        assert len(texts) == 1
        assert 'Podrobný herní obsah' in texts[0]

    def test_has_previous_empty_run_detection(self, tmp_path, monkeypatch):
        db_path = str(tmp_path / 'runs.db')
        database.init_db(db_path)
        monkeypatch.setattr(database, 'DB_PATH', db_path)

        # Předchozí běh 5 hodin předem skončil bez publikace (skipped, ne aborted)
        publish_log.log_decision({
            'action': 'skipped', 'reason': 'no_source_texts',
            'run_id': '20261203_080001', 'topic': 'T1', 'score': 70,
        })
        assert auto_publish._has_previous_empty_run('20261203_130001') is True

        # Pokud mezitím jiný běh publikoval, už to nejsou 2 prázdné běhy za sebou
        publish_log.log_decision({
            'action': 'published', 'run_id': '20261203_110001', 'topic': 'T2', 'score': 80,
        })
        assert auto_publish._has_previous_empty_run('20261203_130001') is False


# ── 12. article_cleanup (C1 media-usage + H11 translation fail-safe + order) ──

class TestArticleCleanupV12:
    def test_is_media_used_elsewhere_fails_safe_on_404(self, monkeypatch):
        resp = MagicMock(status_code=404)
        monkeypatch.setattr(article_cleanup.requests, 'get', lambda *a, **kw: resp)
        assert article_cleanup.is_media_used_elsewhere(999, {10, 11}) is True

    def test_is_media_used_elsewhere_detects_other_owner(self, monkeypatch):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {'exists': True, 'media_id': 999, 'used_by': [10, 55]}
        monkeypatch.setattr(article_cleanup.requests, 'get', lambda *a, **kw: resp)
        assert article_cleanup.is_media_used_elsewhere(999, {10, 11}) is True

        resp.json.return_value = {'exists': True, 'media_id': 999, 'used_by': [10, 11]}
        assert article_cleanup.is_media_used_elsewhere(999, {10, 11}) is False

    def test_run_deletes_post_before_media_and_skips_on_translation_error(self, monkeypatch):
        order = []
        posts = [
            {'id': 10, 'title': {'rendered': 'Err'}, 'lang': 'cs', 'featured_media': 100, 'meta': {}},
            {'id': 20, 'title': {'rendered': 'Ok'}, 'lang': 'cs', 'featured_media': 200, 'meta': {}},
        ]
        monkeypatch.setattr(article_cleanup, 'fetch_old_posts', lambda days: posts)
        monkeypatch.setattr(article_cleanup, 'get_translation_status',
                            lambda pid: (None, False) if pid == 10 else (None, True))
        monkeypatch.setattr(article_cleanup, 'delete_post',
                            lambda pid, dry: order.append(('post', pid)) or True)
        monkeypatch.setattr(article_cleanup, 'delete_media',
                            lambda mid, dry, owner_post_ids=None: order.append(('media', mid)) or True)
        monkeypatch.setattr(article_cleanup, 'log_cleanup', lambda *a, **kw: None)

        article_cleanup.run(dry_run=False, days=30)
        assert order == [('post', 20), ('media', 200)]


# ── 13. backfill_featured --dry-run (H16) ────────────────────────────────────

class TestBackfillFeaturedV12:
    def test_dry_run_never_uploads_media_or_screenshots(self, monkeypatch):
        entry = {'game_name': 'Elden Ring', 'topic': 'Elden Ring DLC', 'title': 'T', 'cs_post_id': 1}
        monkeypatch.setattr(backfill_featured, '_get_post',
                            lambda pid: {'id': pid, 'featured_media': 0, 'meta': {}})
        monkeypatch.setattr(backfill_featured, 'search_game_image', lambda g: 'https://images.igdb.com/a.jpg')
        monkeypatch.setattr(backfill_featured.section_images, 'get_or_fetch_screenshots',
                            lambda *a, **kw: (_ for _ in ()).throw(AssertionError('Must not fetch/upload in dry-run')))
        monkeypatch.setattr(backfill_featured.wp_publisher, 'upload_media',
                            lambda *a, **kw: (_ for _ in ()).throw(AssertionError('Must not upload in dry-run')))

        backfill_featured.heal_entry(entry, dry_run=True)


# ── 14. feed_manager re-enable resets feed_health ────────────────────────────

class TestFeedManagerResetV12:
    def test_reenabling_auto_disabled_feed_resets_health(self, tmp_path, monkeypatch):
        db_path = str(tmp_path / 'fh.db')
        database.init_db(db_path)
        monkeypatch.setattr(database, 'DB_PATH', db_path)

        feeds_path = str(tmp_path / 'custom_feeds.json')
        feeds = [{'id': 'hrej', 'name': 'Hrej.cz', 'url': 'https://hrej.cz/rss', 'lang': 'cs',
                  'enabled': False, 'auto_disabled': True, 'auto_disabled_at': '2026-10-01'}]
        with open(feeds_path, 'w', encoding='utf-8') as f:
            json.dump({'feeds': feeds}, f)
        monkeypatch.setattr(feed_manager, 'FEEDS_FILE', feeds_path)

        feed_health.record_failure('Hrej.cz')
        assert feed_health.get_feed_health('Hrej.cz')['consecutive_failures'] == 1

        updated, err = feed_manager.update_feed('hrej', enabled=True)
        assert err is None
        assert updated['enabled'] is True
        assert 'auto_disabled' not in updated
        assert feed_health.get_feed_health('Hrej.cz')['consecutive_failures'] == 0


# ── 15. Flask Web UI v1.2 (headers, health-costs, test-restore, magic bytes) ─

class TestWebAppV12:
    def test_security_headers_present(self, app_client):
        resp = app_client.get('/health')
        assert resp.headers.get('X-Content-Type-Options') == 'nosniff'
        assert resp.headers.get('X-Frame-Options') == 'DENY'
        assert 'Content-Security-Policy' in resp.headers

    def test_health_costs_endpoint(self, app_client):
        publish_log.log_decision({
            'action': 'published', 'run_id': '20261203_080001',
            'topic': 'T', 'score': 80, 'cost': '$0.0750', 'short_news': True,
        })
        with patch.object(config, 'DASHBOARD_TOKEN', ''):
            resp = app_client.get('/api/decisions/health-costs')
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data['costs_30d']['published_count'] == 1
        assert data['costs_30d']['total_cost_usd'] == pytest.approx(0.075)
        assert 'feeds' in data
        assert data['feeds']['total'] >= 1

    def test_upload_media_rejects_spoofed_content_type(self, app_client):
        with patch.object(config, 'DASHBOARD_TOKEN', 'tok'), \
             patch('wp_publisher.is_configured', return_value=True):
            resp = app_client.post(
                '/api/wp/upload-media',
                headers={'Authorization': 'Bearer tok'},
                data={'file': (io.BytesIO(b'<script>alert(1)</script>'), 'evil.png', 'image/png')},
                content_type='multipart/form-data',
            )
        assert resp.status_code == 400
        assert 'valid image' in json.loads(resp.data)['error'].lower()

    def test_write_article_rejects_invalid_length(self, app_client):
        with patch.object(config, 'DASHBOARD_TOKEN', 'tok'):
            resp = app_client.post(
                '/write-article',
                headers={'Authorization': 'Bearer tok', 'Content-Type': 'application/json'},
                data=json.dumps({'run_id': '20261203_080001', 'topic_index': 0, 'length': 'gigantic'}),
            )
        assert resp.status_code == 400

    def test_feed_test_restore_endpoint(self, app_client, tmp_path, monkeypatch):
        feeds_path = str(tmp_path / 'feeds.json')
        with open(feeds_path, 'w', encoding='utf-8') as f:
            json.dump({'feeds': [{
                'id': 'games-cz', 'name': 'Games.cz', 'url': 'https://games.tiscali.cz/rss',
                'lang': 'cs', 'enabled': False, 'auto_disabled': True,
            }]}, f)
        monkeypatch.setattr(feed_manager, 'FEEDS_FILE', feeds_path)
        rss_xml = b'<?xml version="1.0"?><rss><channel><title>Games</title><item><title>A</title><link>https://games.tiscali.cz/a</link></item></channel></rss>'
        monkeypatch.setattr(net_safety, 'stream_download',
                            lambda *a, **kw: (rss_xml, 'application/xml', 'https://games.tiscali.cz/rss', None))

        with patch.object(config, 'DASHBOARD_TOKEN', 'tok'):
            resp = app_client.post(
                '/api/feeds/games-cz/test-restore',
                headers={'Authorization': 'Bearer tok'},
            )
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data['restored'] is True
        assert data['entries'] == 1
        assert data['feed']['enabled'] is True
