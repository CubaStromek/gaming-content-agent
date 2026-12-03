"""Čisté string transformace nad HTML článku.

Vyčleněno z article_writer.py — testovatelné samostatně, bez závislosti
na Claude API ani síti.
"""

import html as html_module
import json
import re
from html.parser import HTMLParser
from typing import Dict, List, Optional
from urllib.parse import urlparse

from logger import setup_logger

log = setup_logger(__name__)


def build_sources_html(source_urls: List[str], lang: str = 'cs') -> str:
    """Sestaví HTML sekci zdrojů z reálných http(s) URL."""
    if not source_urls:
        return ''

    heading = 'Zdroje' if lang == 'cs' else 'Sources'
    items = []
    for url in source_urls:
        try:
            parsed = urlparse(url)
        except Exception:
            continue
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
            continue
        domain = parsed.netloc.replace('www.', '')
        safe_url = html_module.escape(url, quote=True)
        safe_domain = html_module.escape(domain)
        items.append(f'<li><a href="{safe_url}" target="_blank" rel="noopener noreferrer">{safe_domain}</a></li>')

    if not items:
        return ''
    return f'\n<h2>{heading}</h2>\n<ul>\n' + '\n'.join(items) + '\n</ul>'


# --- Sanitizace LLM-generovaného HTML před publikací do WP -------------------
#
# Obsah článku generuje Claude ze scrapnutých textů třetích stran — škodlivý
# zdroj může modelu podstrčit instrukci vygenerovat <script>/<iframe>. WP user
# má typicky `unfiltered_html`, takže kses nic nevyfiltruje. Allowlist řeší
# obojí. Volá se na SUROVÝ výstup modelu, PŘED vložením vlastního markupu
# (YouTube embed, interní odkazy) — ten už je důvěryhodný.

_ALLOWED_TAGS = {
    # h1 zůstává povolený, aby ho následně odstranil wp_publisher.strip_first_heading
    # (unwrap na holý text by nadpis nechal v článku jako duplicitní řádek)
    'p', 'h1', 'h2', 'h3', 'h4', 'strong', 'em', 'b', 'i', 'u', 'a',
    'ul', 'ol', 'li', 'blockquote', 'hr', 'br', 'figure', 'figcaption',
    'code', 'pre', 'span', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'img',
}
_VOID_TAGS = {'hr', 'br', 'img', 'embed'}
# Tagy, jejichž OBSAH se zahazuje celý (ne jen tag samotný)
_DROP_CONTENT_TAGS = {'script', 'style', 'iframe', 'object', 'embed', 'form', 'svg'}
_ALLOWED_ATTRS = {
    'a': {'href', 'target', 'rel', 'title'},
    'img': {'src', 'alt', 'title', 'width', 'height'},
    '*': {'class'},
}


class _ArticleSanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.out: List[str] = []
        self._drop_stack: List[str] = []

    def _clean_attrs(self, tag, attrs):
        allowed = _ALLOWED_ATTRS.get(tag, set()) | _ALLOWED_ATTRS['*']
        cleaned = []
        for name, value in attrs:
            name = name.lower()
            if name.startswith('on') or name == 'style' or name not in allowed:
                continue
            if name in ('href', 'src'):
                v = (value or '').strip()
                if not v.lower().startswith(('http://', 'https://')):
                    continue
            cleaned.append((name, value))
        return cleaned

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            if tag not in _VOID_TAGS:
                self._drop_stack.append(tag)
            return
        if self._drop_stack or tag not in _ALLOWED_TAGS:
            return  # nepovolený tag zahodit, obsah (text) projde přes handle_data
        attr_str = ''.join(
            f' {n}="{html_module.escape(v or "", quote=True)}"'
            for n, v in self._clean_attrs(tag, attrs)
        )
        self.out.append(f'<{tag}{attr_str}>')

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag in _VOID_TAGS:
            if not self._drop_stack and tag in _ALLOWED_TAGS:
                self.handle_starttag(tag, attrs)
            return
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            if tag in self._drop_stack:
                # Zavři jen odpovídající tag (a vše otevřené uvnitř něj) —
                # cizí uzavírací tag jako </form> uvnitř <iframe> nesmí zavřít <iframe>.
                idx = len(self._drop_stack) - 1 - self._drop_stack[::-1].index(tag)
                del self._drop_stack[idx:]
            return
        if self._drop_stack or tag not in _ALLOWED_TAGS or tag in _VOID_TAGS:
            return
        self.out.append(f'</{tag}>')

    def handle_data(self, data):
        if not self._drop_stack:
            self.out.append(html_module.escape(data, quote=False))

    def handle_entityref(self, name):
        if not self._drop_stack:
            self.out.append(f'&{name};')

    def handle_charref(self, name):
        if not self._drop_stack:
            self.out.append(f'&#{name};')

    def handle_comment(self, data):
        pass  # komentáře z LLM výstupu zahodit (Gutenberg markup přidáváme až po sanitizaci)


def sanitize_article_html(html: str) -> str:
    """Allowlist sanitizace HTML článku z Claude před publikací do WP.

    Zahodí <script>/<iframe>/event handlery/javascript: URL; povolené tagy
    a atributy projdou beze změny. Volat na výstup modelu PŘED přidáním
    vlastního markupu (YouTube embed bloky, interní odkazy).
    """
    if not html:
        return html
    parser = _ArticleSanitizer()
    parser.feed(html)
    parser.close()
    return ''.join(parser.out)


def strip_generated_sources(html: str) -> str:
    """Odstraní AI-generovanou sekci zdrojů (Zdroje/Sources) pokud existuje."""
    return re.sub(
        r'\s*<h2>\s*(?:Zdroje|Sources)\s*</h2>\s*<ul>[\s\S]*?</ul>\s*',
        '',
        html,
        flags=re.IGNORECASE,
    )


def strip_markdown_artifacts(html: str) -> str:
    """Odstraní markdown artefakty, které model občas přidá do HTML výstupu."""
    html = re.sub(r'```html\s*\n?', '', html)
    html = re.sub(r'```\s*$', '', html, flags=re.MULTILINE)
    html = re.sub(r'^#{3,}\s+(.+)$', r'<h3>\1</h3>', html, flags=re.MULTILINE)
    html = re.sub(r'^#{2}\s+(.+)$', r'<h2>\1</h2>', html, flags=re.MULTILINE)
    html = re.sub(r'^#\s+(.+)$', r'<h2>\1</h2>', html, flags=re.MULTILINE)
    html = re.sub(r'^-{3,}\s*$', '<hr>', html, flags=re.MULTILINE)
    html = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', html)
    return html.strip()


def make_first_paragraph_quote(html: str) -> str:
    """Zabalí první <p>...</p> do <blockquote> jako vizuálně odlišený úvod (idempotentní)."""
    if re.search(r'<blockquote\b', html, re.IGNORECASE):
        return html
    return re.sub(
        r'(<p[^>]*>.*?</p>)',
        r'<blockquote class="wp-block-quote">\1</blockquote>',
        html,
        count=1,
        flags=re.DOTALL,
    )


def insert_separators_before_h2(html: str) -> str:
    """Vloží WP blokový oddělovač (<hr>) před každý <h2> kromě prvního (idempotentní)."""
    separator = '\n<hr class="wp-block-separator has-alpha-channel-opacity"/>\n'
    parts = re.split(r'(?=<h2)', html)
    if len(parts) <= 1:
        return html
    result = parts[0] + parts[1]
    for part in parts[2:]:
        if re.search(r'<hr\b[^>]*/?>\s*$', result, re.IGNORECASE):
            result += part
        else:
            result += separator + part
    return result


# --- Deterministická QA brána (nulové API náklady) ----------------------------

_CYRILLIC_HOMOGLYPHS = str.maketrans({
    'А': 'A', 'В': 'B', 'Е': 'E', 'К': 'K', 'М': 'M', 'Н': 'H',
    'О': 'O', 'Р': 'P', 'С': 'C', 'Т': 'T', 'Х': 'X', 'І': 'I',
    'а': 'a', 'е': 'e', 'о': 'o', 'р': 'p', 'с': 'c', 'у': 'y',
    'х': 'x', 'і': 'i', 'ј': 'j',
})
_MIXED_CYRILLIC_WORD_RE = re.compile(
    r'\b(?=[A-Za-zÀ-ž]*[\u0400-\u04FF])(?=[\u0400-\u04FF]*[A-Za-zÀ-ž])[A-Za-zÀ-ž\u0400-\u04FF]+\b'
)
_LEAKED_META_RE = re.compile(
    r'(?:<p>\s*)?(?:\*{0,2}(?:KEYWORD|TITULEK|META(?:_DESCRIPTION)?|RUBRIKA|ENTITA|STORY_CARDS)(?:[\s_]+(?:CZ|CS|EN))?\*{0,2}\s*:[^\n<]*|===\s*(?:ČESKY|ENGLISH)\s*===)(?:\s*</p>)?',
    re.IGNORECASE,
)


def fix_cyrillic_homoglyphs(text: str) -> tuple:
    """Opraví zbloudilou cyrilici uvnitř slov psaných latinkou. Vrací (cleaned, count)."""
    if not text:
        return text, 0
    count = 0

    def _repl(match):
        nonlocal count
        count += 1
        return match.group(0).translate(_CYRILLIC_HOMOGLYPHS)

    return _MIXED_CYRILLIC_WORD_RE.sub(_repl, text), count


def clamp_meta_description(meta: Optional[str], max_len: int = 160) -> Optional[str]:
    """Ořízne příliš dlouhý meta popis na hranici věty nebo slova (max 160 znaků)."""
    if not meta:
        return meta
    meta = ' '.join(meta.split()).strip()
    if len(meta) <= max_len:
        return meta
    truncated = meta[:max_len - 1]
    # Preferuj konec věty v poslední třetině
    last_dot = max(truncated.rfind('. '), truncated.rfind('! '), truncated.rfind('? '))
    if last_dot >= int(max_len * 0.6):
        return truncated[:last_dot + 1].strip()
    last_space = truncated.rfind(' ')
    if last_space >= int(max_len * 0.5):
        truncated = truncated[:last_space]
    return truncated.rstrip(' ,;:-–—') + '…'


def run_article_qa(article: Dict) -> List[str]:
    """Deterministická QA kontrola a čištění vygenerovaného článku (in-place).

    Opraví drobné strojové artefakty (cyrilice uvnitř českých slov, uniklé
    metadata řádky v HTML, přerostlý meta popis) a vrátí seznam varování.
    """
    warnings: List[str] = []

    for field in ('cs', 'en', 'corrected_title', 'en_title', 'meta_description_cs', 'meta_description_en'):
        val = article.get(field)
        if not isinstance(val, str) or not val:
            continue
        cleaned, fixed = fix_cyrillic_homoglyphs(val)
        if fixed:
            article[field] = cleaned
            warnings.append(f"Opravena zbloudilá cyrilice v '{field}' ({fixed}×)")

    for lang_key in ('cs', 'en'):
        body = article.get(lang_key)
        if isinstance(body, str) and _LEAKED_META_RE.search(body):
            article[lang_key] = _LEAKED_META_RE.sub('', body).strip()
            warnings.append(f"Odstraněn uniklý metadata řádek z '{lang_key}' HTML")

    for meta_key in ('meta_description_cs', 'meta_description_en'):
        meta = article.get(meta_key)
        if isinstance(meta, str) and len(meta) > 160:
            article[meta_key] = clamp_meta_description(meta, 160)
            warnings.append(f"Meta popis '{meta_key}' zkrácen na <=160 znaků")

    for cards_key in ('story_cards_cs', 'story_cards_en'):
        cards = article.get(cards_key)
        if not isinstance(cards, list):
            continue
        valid_cards = []
        for card in cards:
            if not isinstance(card, dict):
                continue
            h = str(card.get('heading') or '').strip()
            b = str(card.get('body') or '').strip()
            if h and b:
                h, _ = fix_cyrillic_homoglyphs(h)
                b, _ = fix_cyrillic_homoglyphs(b)
                valid_cards.append({'heading': h[:60], 'body': b[:220]})
        article[cards_key] = valid_cards

    for w in warnings:
        log.warning("QA: %s", w)
    return warnings


ENTITY_TYPES = ('hra', 'znacka')

# Znaky, které v kanonickém jménu značky/hry nemají co dělat — jejich výskyt
# znamená, že LLM místo jména vrátilo popis události ("Roblox v krizi: akcie…").
_ENTITY_JUNK = re.compile(r'[:;–—]|\.\.\.')


def parse_entity(raw: str) -> tuple:
    """Rozparsuje řádek `ENTITA: Nintendo | znacka` na (jméno, typ).

    Vrací (None, None), když jméno nevypadá jako kanonický název — LLM občas
    ignoruje formát a napíše celou českou větu tématu. Právě ta se dřív
    posílala do IGDB jako dotaz a vracela náhodný screenshot cizí hry, takže
    raději nic než hádat: volající pak spadne na brand logo.
    """
    if not raw:
        return None, None

    # Pořadí: markdown zvenku, teprve pak uvozovky (**"Roblox"** → Roblox).
    parts = [p.strip().strip('*').strip('"\'').strip() for p in raw.split('|')]
    name = parts[0] if parts else ''
    kind = parts[1].lower() if len(parts) > 1 else ''

    if not name or _ENTITY_JUNK.search(name):
        return None, None
    # Kanonické názvy jsou krátké; delší řetězec je věta, ne jméno.
    if len(name) > 40 or len(name.split()) > 6:
        return None, None
    if kind not in ENTITY_TYPES:
        # Typ chybí nebo je nesmyslný — jméno je použitelné, typ neznámý.
        log.warning("ENTITA bez platného typu: '%s' (typ '%s')", name, kind)
        return name, None

    return name, kind


def extract_story_cards(text: str, lang: str) -> Optional[List[Dict]]:
    """Najde STORY_CARDS <lang>: [...] v AI výstupu, vrátí list dictů nebo None.

    Robustní bracket-matching parser — JSON může obsahovat zalomení řádků
    i vnořené uvozovky.
    """
    label = f'STORY_CARDS {lang}:'
    idx = text.find(label)
    if idx == -1:
        return None
    start = text.find('[', idx)
    if start == -1:
        return None

    depth = 0
    in_string = False
    escape = False
    end = -1
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == '\\' and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == '[':
            depth += 1
        elif ch == ']':
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end == -1:
        log.warning("STORY_CARDS %s: chybí uzavírací závorka, fallback aktivní", lang)
        return None

    raw = text[start:end]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        log.warning("STORY_CARDS %s: JSON parse error (%s), fallback aktivní", lang, e)
        return None

    if not isinstance(data, list):
        return None

    cards = []
    for item in data:
        if not isinstance(item, dict):
            continue
        heading = (item.get('heading') or '').strip()
        body = (item.get('body') or '').strip()
        if not body:
            continue
        cards.append({'heading': heading[:60], 'body': body[:200]})

    if not cards:
        return None
    return cards[:5]
