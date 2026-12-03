"""HTML a česká typografie krátkých novinek před náhledem a publikací."""

import re

from bs4 import BeautifulSoup

from article_postprocess import sanitize_article_html, strip_markdown_artifacts


def format_czech_typography(text: str) -> str:
    """Jednoznačné znakové náhrady stejné délky. Číselná označení her a verzí se nemění."""
    # Nezlomitelná mezera za jednopísmennou předložkou/spojkou — vynechat anglické
    # přivlastňovací 's / ’s (Baldur’s Gate, Assassin’s Creed).
    text = re.sub(r"(?<![\w'’‘])([vkszouai])[ \t\n\r](?=\S)", r'\1' + '\u00a0', text, flags=re.I)
    text = re.sub(r'(?<=\d) (?=\d{3}(?!\d))', '\u00a0', text)
    text = re.sub(
        r'(?<![\w.])(\d+)\.(\d{2})(?=\s+(?:eur[ao]?|dolar\w*|korun\w*|Kč|USD)\b)',
        r'\1,\2', text, flags=re.I,
    )
    text = re.sub(r'(?<!\w)"([^"\n]*?\S)"', r'„\1“', text)
    text = re.sub(
        r'(?:^|(?<=[\s(\[„]))“([^“”\n]*?\S)”(?=$|[\s.,;:!?)\]])',
        r'„\1“', text,
    )
    # Anglické jednoduché uvozovky ‘…’ převedeme na české ‚…‘, ale nepárujeme
    # českou uzavírací ‘ za tečkou s anglickým apostrofem ’ uvnitř slova (Baldur’s).
    return re.sub(
        r'(?:^|(?<=[\s(\[„]))‘((?:[^‘’\n]|(?<=\w)’(?=\w))*?\S)’(?=$|[\s.,;:!?)\]“”])',
        r'‚\1‘', text,
    )


_DOMAIN = r'(?:[a-z0-9-]+\.)+[a-z]{2,63}'
# Holá doména s cestou (example.games/videos/1) vyžaduje lowercase/číslo na začátku
# pathu, aby se nesmazaly zápisy obchodů v próze typu "GOG.com/Steamu".
_URL = re.compile(
    rf'''\b(?:(?i:https?://|www\.)[^\s<>"„“”]+|(?i:{_DOMAIN})/[a-z0-9][^\s<>"„“”]*)'''
)


def _remove_urls(text: str) -> str:
    if not _URL.search(text):
        return text
    # Zachová i text odkazu, pokud model do HTML omylem vložil Markdown.
    text = re.sub(r'\[([^\]\n]+)\]\((?:https?://|www\.)[^)\s]+\)', r'\1', text, flags=re.I)
    text = _URL.sub(lambda m: re.search(r'[.,;:!?)\]]*$', m[0])[0], text)
    text = re.sub(r'\(\s*\)|\[\s*\]', '', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    return re.sub(r'[ \t]+(?=[.,;:!?])', '', text)


def format_short_news_html(html: str, lang: str) -> str:
    """Uloží jen tělo článku. H1 a případný ověřený trailer přidává publikace."""
    html = re.sub(r'(?m)^#\s+[^\n]+$', '', html)
    html = sanitize_article_html(strip_markdown_artifacts(html))
    soup = BeautifulSoup(html, 'html.parser')
    for heading in soup.find_all(['h2', 'h3', 'h4']):
        if heading.get_text(strip=True).casefold().rstrip(':') in {'zdroje', 'sources'}:
            for sibling in list(heading.next_siblings):
                if sibling.name in {'h2', 'h3', 'h4'}:
                    break
                sibling.extract()
            heading.decompose()
    for tag in soup.find_all(['h1', 'hr', 'img']):
        tag.decompose()
    for tag in soup.find_all('blockquote'):
        if tag.find('p'):
            tag.unwrap()
        else:
            tag.name = 'p'

    for tag in soup.find_all(True):
        if tag.name in {'li', 'div'}:
            if tag.find(['p', 'h2', 'h3', 'h4', 'div', 'li']):
                tag.unwrap()
                continue
            tag.name = 'p'
        elif tag.name in {'h3', 'h4'}:
            tag.name = 'h2'
        if tag.name not in {'p', 'h2', 'b', 'strong', 'em', 'i', 'br'}:
            tag.unwrap()
        else:
            tag.attrs.clear()
    for node in list(soup.strings):
        clean = _remove_urls(str(node))
        if clean != node:
            node.replace_with(clean)

    if not soup.find(['p', 'h2']) and soup.get_text(strip=True):
        paragraph = soup.new_tag('p')
        for child in list(soup.contents):
            paragraph.append(child.extract())
        soup.append(paragraph)
    for block in soup.find_all(['p', 'h2']):
        content = block.get_text(strip=True)
        domain_only = block.name == 'p' and re.fullmatch(_DOMAIN + r'[/.]?', content, re.I)
        if not re.search(r'\w', content) or domain_only:
            block.decompose()
            continue
        if lang == 'cs':
            # Stejně dlouhé náhrady v celém odstavci fungují i přes <strong>.
            nodes = list(block.strings)
            joined = ''.join(nodes)
            formatted = format_czech_typography(joined)
            if len(formatted) == len(joined):
                offset = 0
                for node in nodes:
                    end = offset + len(node)
                    if formatted[offset:end] != node:
                        node.replace_with(formatted[offset:end])
                    offset = end
            else:
                for node in nodes:
                    updated = format_czech_typography(str(node))
                    if updated != node:
                        node.replace_with(updated)

    lead = soup.find('p')
    if not lead:
        return ''
    quote = soup.new_tag('blockquote', attrs={'class': 'wp-block-quote'})
    quote.append(lead.extract())
    soup.insert(0, quote)
    for heading in soup.find_all('h2')[1:]:
        heading.name = 'p'
    return str(soup).strip()
