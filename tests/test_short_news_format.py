from bs4 import BeautifulSoup

from short_news_format import format_czech_typography, format_short_news_html


def test_title_uses_czech_spacing_and_quotes_without_changing_names_or_versions():
    title = '"Euro Truck Simulator 2" v patchi 1.60 přilákal 101 783 hráčů'
    assert format_czech_typography(title) == (
        '„Euro Truck Simulator 2“ v\u00a0patchi 1.60 přilákal 101\u00a0783 hráčů'
    )
    assert format_czech_typography('DLC k verzi 1.49.99 stojí 4.99 eura.') == (
        'DLC k\u00a0verzi 1.49.99 stojí 4,99 eura.'
    )


def test_one_lead_with_typography_across_inline_elements_and_escaped_text():
    html = ('<h1>Titulek</h1><p>Hráči v <strong>Arše</strong> '
            'a <em>v</em> DLC čtou "tipy &amp; triky".</p><h2>Datum</h2><p>Tělo.</p>')
    assert format_short_news_html(html, 'cs') == (
        '<blockquote class="wp-block-quote"><p>Hráči v\u00a0<strong>Arše</strong> '
        'a\u00a0<em>v</em>\u00a0DLC čtou „tipy &amp; triky“.</p></blockquote>'
        '<h2>Datum</h2><p>Tělo.</p>'
    )


def test_existing_quote_is_idempotent_and_extra_quote_keeps_its_text():
    html = ('<blockquote><strong>Úvod.</strong></blockquote>'
            '<blockquote><p>Druhá zpráva.</p></blockquote><hr/><p>Závěr.</p>')
    once = format_short_news_html(html, 'cs')
    assert format_short_news_html(once, 'cs') == once
    assert once == ('<blockquote class="wp-block-quote"><p><strong>Úvod.</strong></p>'
                    '</blockquote><p>Druhá zpráva.</p><p>Závěr.</p>')


def test_model_urls_and_sources_are_removed_but_facts_survive():
    html = ('<p>Trailer je venku.</p><p>https://youtu.be/abcd</p>'
            '<p><a href="https://example.org">Verze 1.5</a> vyjde 12. listopadu '
            '(https://example.org/update). Potvrzuje [datum](https://example.org).</p>'
            '<h2>Zdroje</h2><ul><li><a href="https://example.org">Redakce</a></li></ul>')
    assert format_short_news_html(html, 'cs') == (
        '<blockquote class="wp-block-quote"><p>Trailer je venku.</p></blockquote>'
        '<p>Verze 1.5 vyjde 12. listopadu. Potvrzuje datum.</p>'
    )


def test_english_retains_english_punctuation_and_spacing():
    html = ('<p>A new patch for "Arma" costs 4.99 euros.</p>'
            '<h2>PC</h2><p>More.</p><h2>Xbox</h2><p>Later.</p>')
    result = BeautifulSoup(format_short_news_html(html, 'en'), 'html.parser')
    assert result.blockquote.get_text() == 'A new patch for "Arma" costs 4.99 euros.'
    assert len(result.find_all('h2')) == 1
    assert 'Xbox' in result.get_text()


def test_empty_input_and_markdown_title():
    assert format_short_news_html('', 'cs') == ''
    assert format_short_news_html('# Nadpis\n<p>Ano.</p>', 'cs') == (
        '<blockquote class="wp-block-quote"><p>Ano.</p></blockquote>'
    )


def test_lead_precedes_misplaced_subheading_and_source_paragraphs_are_omitted():
    html = ('<h2>Listopadový patch</h2><p>A v pátek se otevře i\nk testování.</p>'
            '<p>Hra na itch.io přidá level.</p><h2><strong>Zdroje:</strong></h2>'
            '<p><a href="https://ign.com/news">IGN</a></p><p>PC Gamer</p>')
    assert format_short_news_html(html, 'cs') == (
        '<blockquote class="wp-block-quote"><p>A\u00a0v\u00a0pátek se otevře '
        'i\u00a0k\u00a0testování.</p></blockquote><h2>Listopadový patch</h2>'
        '<p>Hra na itch.io přidá level.</p>'
    )


def test_strips_bare_domain_reference_and_path_but_preserves_named_store_in_prose():
    html = ('<p>GOG.com debuts a trailer (example.games/videos/1).</p>'
            '<p>example.games</p><p>The game launches on PC.</p>')
    assert format_short_news_html(html, 'en') == (
        '<blockquote class="wp-block-quote"><p>GOG.com debuts a trailer.</p></blockquote>'
        '<p>The game launches on PC.</p>'
    )
