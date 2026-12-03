"""
YouTube Embed - detekce video referencí v článku a vložení YouTube embedu.
Používá yt-dlp pro vyhledávání na YouTube (žádný API klíč).
"""

import os
import re
import subprocess
import json
import sys
import unicodedata
from urllib.parse import parse_qs, urlparse

import requests

from logger import setup_logger

log = setup_logger(__name__)

# Klíčová slova signalizující odkaz na video
_VIDEO_KEYWORDS_CS = re.compile(
    r'\b(trailer|video|ukázk[auy]|záběr[yů]|gameplay|teaser|reveal)\b',
    re.IGNORECASE,
)
_VIDEO_KEYWORDS_EN = re.compile(
    r'\b(trailer|video|footage|gameplay|teaser|reveal|announcement)\b',
    re.IGNORECASE,
)

_YOUTUBE_EMBED_TEMPLATE = (
    '<!-- wp:embed {{"url":"https://www.youtube.com/watch?v={video_id}",'
    '"type":"video","providerNameSlug":"youtube","responsive":true,'
    '"className":"wp-embed-aspect-16-9 wp-has-aspect-ratio"}} -->\n'
    '<figure class="wp-block-embed is-type-video is-provider-youtube '
    'wp-block-embed-youtube wp-embed-aspect-16-9 wp-has-aspect-ratio">'
    '<div class="wp-block-embed__wrapper">\n'
    'https://www.youtube.com/watch?v={video_id}\n'
    '</div></figure>\n'
    '<!-- /wp:embed -->'
)


def has_video_reference(html: str, lang: str = 'cs') -> bool:
    """Zjistí, jestli článek zmiňuje video/trailer."""
    pattern = _VIDEO_KEYWORDS_CS if lang == 'cs' else _VIDEO_KEYWORDS_EN
    return bool(pattern.search(html))


# Kolik kandidátů z vyhledávání zkoušet, než to vzdáme
_SEARCH_CANDIDATES = 5


def _yt_dlp_bin() -> str:
    """yt-dlp ze stejného adresáře jako Python interpreter (venv/bin/), jinak PATH."""
    path = os.path.join(os.path.dirname(sys.executable), 'yt-dlp')
    return path if os.path.isfile(path) else 'yt-dlp'


def search_youtube(query: str, max_results: int = _SEARCH_CANDIDATES) -> list:
    """
    Vyhledá videa na YouTube pomocí yt-dlp FLAT searchem (bez plné extrakce
    jednotlivých videí). Plná extrakce padala na age-restricted výsledcích
    ("Sign in to confirm your age") a bot-checku — kvůli tomu embed v produkci
    nefungoval od 21. 7. 2026. Flat search vrací id/title/url bez těchto pádů.

    Vrací seznam dict s 'id', 'title', 'url'.
    """
    try:
        result = subprocess.run(
            [
                _yt_dlp_bin(),
                f'ytsearch{max_results}:{query}',
                '--flat-playlist',
                '--dump-json',
                '--no-download',
                '--quiet',
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )

        # stdout parsovat i při returncode != 0 — částečné výsledky se počítají
        videos = []
        for line in result.stdout.strip().split('\n'):
            if not line:
                continue
            try:
                data = json.loads(line)
                vid = (data.get('id') or '').strip()
                # YouTube video ID má 11 znaků; tolerujeme 2–20 znaků (test mocky),
                # ale odmítáme kanálová ID (UC..., 24 znaků), playlisty (34) i neplatné znaky.
                if not re.fullmatch(r'[A-Za-z0-9_-]{2,20}', vid):
                    continue
                videos.append({
                    'id': vid,
                    'title': data.get('title', ''),
                    'url': data.get('url') or data.get('webpage_url')
                        or f'https://www.youtube.com/watch?v={vid}',
                })
            except json.JSONDecodeError:
                continue

        if not videos and result.returncode != 0:
            # Konec stderr, ne začátek — začátek bývá jen urllib3 warning
            log.warning("yt-dlp search failed: %s", result.stderr[-300:])

        return videos

    except subprocess.TimeoutExpired:
        log.warning("yt-dlp search timeout for query: %s", query)
        return []
    except FileNotFoundError:
        log.error("yt-dlp not found. Install: pip install yt-dlp")
        return []
    except Exception as e:
        log.warning("YouTube search error: %s", e)
        return []


def check_embeddable(video_id: str):
    """
    Ověří plnou extrakcí, jestli video půjde přehrát v embedu na webu.

    Vrací:
        True  — extrakce OK, age_limit 0 a embed není zakázaný
        False — PROKÁZANĚ nehratelné: age-restricted (YouTube v embedu
                nepřehraje, jen šedý box "Watch on YouTube") nebo vypnutý embed
        None  — nelze zjistit (bot-check "confirm you're not a bot", POT
                provider, síť…) — to blokuje jen náš scraper, ne návštěvníky,
                video je pro embed pravděpodobně v pořádku
    """
    if not video_id or not re.fullmatch(r'[A-Za-z0-9_-]{2,20}', str(video_id)):
        return False
    try:
        result = subprocess.run(
            [
                _yt_dlp_bin(),
                f'https://www.youtube.com/watch?v={video_id}',
                '--dump-json',
                '--no-download',
                '--no-playlist',
                '--quiet',
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        return None

    if result.returncode == 0:
        try:
            data = json.loads(result.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return None
        if (data.get('age_limit') or 0) > 0:
            return False
        if data.get('playable_in_embed') is False:
            return False
        return True

    stderr_low = (result.stderr or '').lower()
    if any(marker in stderr_low for marker in (
        'confirm your age',
        'video unavailable',
        'private video',
        'has been removed',
        'this video is no longer available',
    )):
        return False
    return None


# Markery titulků, které skoro jistě nejsou oficiální video ke hře
# (fanouškovské "concept" trailery neexistujících filmů apod.)
_FAKE_TITLE_MARKERS = ('concept', 'fan made', 'fan-made')
_TITLE_STOPWORDS = {'the', 'of', 'and', 'for', 'a', 'an'}


def title_matches_game(title: str, game_name: str) -> bool:
    """
    Hrubá kontrola, že video patří ke hře: aspoň polovina významových tokenů
    z názvu hry je v titulku videa. Chrání před úplně cizími videi — reálné
    případy z backfillu 6. 8.: 'Red Odyssey' (indie) → trailer na film Jason
    Bourne 6, 'Assassin's Creed Odyssey' → Nolanův film The Odyssey.
    Záměrně volná (FF 14 vs XIV projde) — je to lapač nesmyslů, ne přesný match.
    """
    t = title.lower()
    if any(m in t for m in _FAKE_TITLE_MARKERS):
        return False
    # Interpunkci v titulku kolabovat — jinak token "stalker" nikdy nematchne
    # titulek "S.T.A.L.K.E.R. 2: ..." a filtr odmítne všechny oficiální trailery
    collapsed_title = re.sub(r'[^a-z0-9]+', '', t)
    g = game_name.lower()
    tokens = [tok for tok in re.findall(r'[a-z0-9]+', g)
              if len(tok) > 1 and tok not in _TITLE_STOPWORDS]
    if not tokens:
        # game_name je samý akronym/číslo ("S.T.A.L.K.E.R. 2") — porovnej
        # celé zkolabované názvy
        collapsed_game = re.sub(r'[^a-z0-9]+', '', g)
        return not collapsed_game or collapsed_game in collapsed_title
    hits = sum(1 for tok in tokens if tok in t or tok in collapsed_title)
    return hits * 2 >= len(tokens)


def find_embeddable_video(query: str, game_name: str = None):
    """
    Flat search + výběr prvního kandidáta, který (a) odpovídá hře podle
    titulku (jen když je game_name zadané) a (b) není prokazatelně
    nehratelný v embedu (přeskočí age-restricted videa — např. Onimusha
    trailery, kde jsou první DVA výsledky 18+).

    Vrací dict {'id', 'title', 'url'} nebo None.
    """
    candidates = search_youtube(query)
    for video in candidates:
        if game_name and not title_matches_game(video['title'], game_name):
            log.info("Kandidát '%s' neodpovídá hře '%s', zkouším další",
                     video['title'], game_name)
            continue
        verdict = check_embeddable(video['id'])
        if verdict is False:
            log.info("Kandidát '%s' je age-restricted/bez embedu, zkouším další",
                     video['title'])
            continue
        return video
    return None


def build_youtube_gutenberg_block(video_id: str) -> str:
    """Vrátí WordPress Gutenberg embed blok pro bezpečné alfanumerické YouTube ID."""
    if not re.fullmatch(r'[\w-]{3,20}', video_id or '', re.ASCII):
        raise ValueError(f"Neplatné YouTube video_id: {video_id!r}")
    return _YOUTUBE_EMBED_TEMPLATE.format(video_id=video_id)


# Přesné URL identit oficiálních kanálů platforem, hlavních herních vydavatelů
# a velkých herních show z YouTube oEmbed (porovnáváno normalizovaně lowercase bez /).
_PLATFORM_CHANNELS = {
    # Platformy
    'https://www.youtube.com/@playstation', 'https://www.youtube.com/channel/uc-2y8dqb0s6dtpxngakojka',
    'https://www.youtube.com/@xbox', 'https://www.youtube.com/channel/ucjbp_7rudbuybd1legwej8g',
    'https://www.youtube.com/@nintendoamerica', 'https://www.youtube.com/channel/ucgiy_o-8vw4rfx98klmkvrg',
    'https://www.youtube.com/@valve', 'https://www.youtube.com/@steam',
    # Hlavní vydavatelé a studia
    'https://www.youtube.com/@rockstargames',
    'https://www.youtube.com/@cdprojektred', 'https://www.youtube.com/@thewitcher', 'https://www.youtube.com/@cyberpunkgame',
    'https://www.youtube.com/@ubisoft',
    'https://www.youtube.com/@ea', 'https://www.youtube.com/@easports',
    'https://www.youtube.com/@blizzard',
    'https://www.youtube.com/@bethesda',
    'https://www.youtube.com/@capcomusa', 'https://www.youtube.com/@capcom',
    'https://www.youtube.com/@squareenix',
    'https://www.youtube.com/@bandainamcoamerica', 'https://www.youtube.com/@bandainamcoentertainment',
    'https://www.youtube.com/@fromsoftware',
    'https://www.youtube.com/@sega',
    'https://www.youtube.com/@konami',
    'https://www.youtube.com/@epicgames',
    'https://www.youtube.com/@devolverdigital',
    # Velké herní show
    'https://www.youtube.com/@thegameawards',
    'https://www.youtube.com/@summergamefest',
}


def _norm_channel_url(url: str) -> str:
    return (url or '').strip().rstrip('/').lower()


def source_video_ids(content):
    """ID ze skutečných odkazů a embedů v těle podkladového článku."""
    ids = []
    for tag in content.select('a[href], iframe[src]'):
        try:
            url = urlparse(tag.get('href') or tag.get('src') or '')
        except ValueError:
            continue
        if url.scheme not in ('', 'http', 'https'):
            continue
        host = url.hostname
        path = url.path.strip('/').split('/')
        video_id = ''
        if host == 'youtu.be' and len(path) == 1:
            video_id = path[0]
        elif host in ('www.youtube.com', 'youtube.com', 'www.youtube-nocookie.com'):
            if path == ['watch']:
                video_id = parse_qs(url.query).get('v', [''])[0]
            elif len(path) == 2 and path[0] == 'embed':
                video_id = path[1]
        if re.fullmatch(r'[\w-]{11}', video_id, re.ASCII) and video_id not in ids:
            ids.append(video_id)
    return ids


def _normalized_video_title(title: str) -> str:
    text = unicodedata.normalize('NFKC', title).casefold()
    return ' '.join(re.findall(r'[^\W_]+', text))


def find_official_news_trailer(topic: dict):
    """Pro zprávu o traileru přijme jen přesný název hry a známý kanál."""
    game = (topic.get('game_name') or '').strip()
    news_title = f"{topic.get('topic', '')} {topic.get('title', '')}"
    ids = topic.get('source_video_ids')
    if not ids or len(ids) > 4 or not game or game == 'N/A' or not (
        topic.get('status_tag') == 'trailer' or re.search(r'\b(?:trailer|teaser)\w*', news_title, re.I)
    ):
        return None

    name = _normalized_video_title(game)
    if not name:
        return None
    # Celý název včetně čísla dílu/DLC a jen obvyklý popis traileru či teaseru.
    # Vyloučí např. „Hades II“ pro „Hades“ i „Trailer Reaction“.
    title_pattern = re.compile(
        re.escape(name) + r' (?:(?:official|announcement|launch|release|date|'
        r'gameplay|cinematic|story|reveal|teaser|final|overview|world|premiere) )*(?:trailer|teaser)'
        r'(?: (?:ps[45]|games|xbox|series|x|s|one|nintendo|switch|2|pc))*'
    )
    verified = []
    for video_id in dict.fromkeys(ids):
        if not re.fullmatch(r'[\w-]{11}', video_id, re.ASCII):
            continue
        url = f'https://www.youtube.com/watch?v={video_id}'
        try:
            response = requests.get('https://www.youtube.com/oembed',
                                    params={'url': url, 'format': 'json'}, timeout=5)
            response.raise_for_status()
            video = response.json()
        except (requests.RequestException, ValueError):
            continue
        if (isinstance(video, dict) and _norm_channel_url(video.get('author_url')) in _PLATFORM_CHANNELS
                and title_pattern.fullmatch(_normalized_video_title(video.get('title') or ''))):
            verified.append(url)
    return verified[0] if len(verified) == 1 else None


def prepare_short_news(article: dict, topic: dict):
    """V obou jazykových verzích je povolen jen jeden odkaz pod perexem."""
    from short_news_format import format_short_news_html

    url = find_official_news_trailer(topic)
    for lang in ('cs', 'en'):
        if article.get(lang):
            html = format_short_news_html(article[lang], lang)
            if url:
                html = html.replace('</blockquote>', f'</blockquote>\n<p><a href="{url}">{url}</a></p>', 1)
            article[lang] = html
    return article


def _find_video_paragraph_index(html: str, lang: str = 'cs') -> int:
    """
    Najde index konce <p> tagu, který obsahuje video klíčové slovo.
    Vrací pozici v HTML stringu (konec tagu) nebo -1.
    Přeskakuje <p> uvnitř <blockquote> — embed má být samostatný blok.
    """
    pattern = _VIDEO_KEYWORDS_CS if lang == 'cs' else _VIDEO_KEYWORDS_EN

    # Najdi všechny blockquote rozsahy, abychom je přeskočili
    blockquote_ranges = [
        (m.start(), m.end())
        for m in re.finditer(r'<blockquote[\s\S]*?</blockquote>', html, re.DOTALL)
    ]

    for match in re.finditer(r'<p[^>]*>.*?</p>', html, re.DOTALL):
        # Přeskoč <p> uvnitř blockquote
        inside_bq = any(start <= match.start() < end for start, end in blockquote_ranges)
        if inside_bq:
            continue
        if pattern.search(match.group()):
            return match.end()

    return -1


def _align_after_gutenberg_close(html: str, pos: int) -> int:
    """Pokud bezprostředně po `pos` následuje uzavírací Gutenberg komentář
    (`<!-- /wp:paragraph -->`, `<!-- /wp:quote -->`), posune pozici až ZA něj,
    aby se embed nevkládal dovnitř existujícího bloku (kritické pro backfill_youtube)."""
    m = re.match(r'\s*<!--\s*/wp:[\w/-]+\s*-->', html[pos:])
    return pos + m.end() if m else pos


def _align_before_gutenberg_open(html: str, pos: int) -> int:
    """Pokud těsně před `pos` (např. `<h2`) stojí otevírací Gutenberg komentář
    (`<!-- wp:heading ... -->`), posune pozici PŘED něj."""
    m = re.search(r'<!--\s*wp:heading\b[^>]*-->\s*$', html[:pos])
    return m.start() if m else pos


def _insert_embed_block(html: str, embed_block: str, lang: str = 'cs') -> str:
    """Vloží embed blok na nejlepší pozici v HTML (Gutenberg-aware)."""
    # 1. Najdi odstavec s video klíčovým slovem (mimo blockquote)
    insert_pos = _find_video_paragraph_index(html, lang)

    if insert_pos > 0:
        pos = _align_after_gutenberg_close(html, insert_pos)
        return html[:pos] + embed_block + html[pos:]

    # 2. Fallback: konec úvodu — před první <h2> sekci (a před jeho <!-- wp:heading -->)
    h2_match = re.search(r'<h2[\s>]', html)
    if h2_match:
        pos = _align_before_gutenberg_open(html, h2_match.start())
        return html[:pos] + embed_block + html[pos:]

    # 3. Fallback: vlož za blockquote (a za jeho <!-- /wp:quote -->)
    bq_match = re.search(r'</blockquote>', html)
    if bq_match:
        pos = _align_after_gutenberg_close(html, bq_match.end())
        return html[:pos] + embed_block + html[pos:]

    # 4. Poslední fallback: přidej na konec
    return html + embed_block


def force_embed_youtube(html: str, video_id: str, lang: str = 'cs') -> str:
    """
    Vloží YouTube embed do HTML bez kontroly klíčových slov.
    Jediný vstup z publish_pipeline — hledání i rozhodnutí, JESTLI embedovat,
    řeší publish_pipeline.embed_youtube (jedno video pro CZ i EN verzi).
    """
    embed_block = '\n' + build_youtube_gutenberg_block(video_id) + '\n'
    return _insert_embed_block(html, embed_block, lang)
