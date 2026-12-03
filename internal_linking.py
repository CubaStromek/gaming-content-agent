"""
Internal Linking - automatické prolinkování článků uvnitř webu

Před publishem:
1. Ve vygenerovaném textu najde první výskyt každého tagu a obalí ho <a href="/tag/<slug>/">
2. Na konec článku (před sekci Zdroje) vloží sekci "Související články" s 3 staršími posty
   se stejnými tagy, v aktuálním jazyce (Polylang).

SEO přínos: lepší crawlovatelnost, distribuce autority, delší čas na webu.
"""

import html as html_module
import re
from html import escape as html_escape
from typing import Optional, List, Dict
import requests
import config
from logger import setup_logger
from wp_publisher import _auth_headers, _api_url, _http_get

log = setup_logger(__name__)


def _matches_lang_url(url: str, lang: str) -> bool:
    """Client-side pojistka pro Polylang Free (EN posty mají /en/ prefix v permalinku)."""
    if not url or not lang:
        return True
    has_en = '/en/' in url
    return has_en if lang == 'en' else not has_en


def get_tag_details(tag_name: str, lang: str = 'cs') -> Optional[dict]:
    """
    Najde WP tag podle jména a vrátí {'id', 'slug', 'name'}.
    Respektuje jazyk (Polylang) — v EN preferuje -en slug / serverový lang filtr.
    """
    if not tag_name or not tag_name.strip():
        return None

    tag_name = tag_name.strip()

    try:
        params = {'search': tag_name, 'per_page': 20}
        if lang:
            params['lang'] = lang

        resp = _http_get(
            _api_url('tags'),
            headers=_auth_headers(),
            params=params,
            timeout=10,
        )
        if resp.status_code != 200:
            return None

        tags = resp.json()
        exact = [t for t in tags if t.get('name', '').lower() == tag_name.lower()]
        if not exact:
            return None
        # Pojistka proti Polylang Free ignorujícímu ?lang= — u EN preferuj -en slug, u CS bez -en
        if lang == 'en':
            for t in exact:
                if (t.get('slug') or '').endswith('-en') or '/en/' in (t.get('link') or ''):
                    return {'id': t['id'], 'slug': t['slug'], 'name': t['name']}
        elif lang == 'cs':
            for t in exact:
                if not (t.get('slug') or '').endswith('-en') and '/en/' not in (t.get('link') or ''):
                    return {'id': t['id'], 'slug': t['slug'], 'name': t['name']}
        t = exact[0]
        return {'id': t['id'], 'slug': t['slug'], 'name': t['name']}
    except Exception as e:
        log.warning("get_tag_details selhalo pro '%s': %s", tag_name, e)

    return None


def fetch_tag_details_map(tag_names: list, lang: str = 'cs') -> Dict[str, dict]:
    """
    Stáhne detaily všech tagů jedním průchodem (1 API call na tag).
    Vrací dict {tag_name: {'id', 'slug', 'name'}} — jen pro nalezené tagy.
    Sdílí se mezi inject_tag_links a related-posts logikou, aby se
    get_tag_details nevolalo 2x na každý tag.
    """
    details_map: Dict[str, dict] = {}
    for tn in tag_names or []:
        tn = (tn or '').strip()
        if not tn or tn in details_map:
            continue
        d = get_tag_details(tn, lang=lang)
        if d:
            details_map[tn] = d
    return details_map


def _build_tag_url(slug: str, lang: str = 'cs') -> str:
    """Vrátí URL na tag archive (respektuje Polylang prefix /en/)."""
    base = config.WP_URL.rstrip('/')
    prefix = '/en' if lang == 'en' else ''
    return f"{base}{prefix}/tag/{slug}/"


def _replace_first_outside_tags(html: str, needle: str, replacement: str):
    """
    Nahradí první výskyt `needle` v HTML textu, ale jen:
    - mimo HTML tagy a komentáře (<!-- ... -->)
    - mimo už existující <a>...</a> linky
    - mimo nadpisy <h1>..<h6>
    - mimo <figure> (YouTube/media embedy), <code> a <pre>

    Vrací (new_html, replaced_bool).
    """
    tokens = re.split(r'(<!--[\s\S]*?-->|<[^>]+>)', html)

    in_link = 0
    in_heading = 0
    in_skip_block = 0
    pattern = re.compile(r'\b' + re.escape(needle) + r'\b', re.IGNORECASE)

    for i, tok in enumerate(tokens):
        if tok.startswith('<'):
            tl = tok.lower()
            if tl.startswith('<!--'):
                continue
            if re.match(r'<a[\s>]', tl):
                in_link += 1
            elif tl.startswith('</a>'):
                in_link = max(0, in_link - 1)
            elif re.match(r'<h[1-6][\s>]', tl):
                in_heading += 1
            elif re.match(r'</h[1-6]>', tl):
                in_heading = max(0, in_heading - 1)
            elif re.match(r'<(?:figure|code|pre)[\s>]', tl):
                in_skip_block += 1
            elif re.match(r'</(?:figure|code|pre)>', tl):
                in_skip_block = max(0, in_skip_block - 1)
            continue

        if in_link or in_heading or in_skip_block:
            continue

        m = pattern.search(tok)
        if m:
            start, end = m.span()
            matched_text = tok[start:end]
            tokens[i] = tok[:start] + replacement.replace('{MATCH}', matched_text) + tok[end:]
            return (''.join(tokens), True)

    return (html, False)


def inject_tag_links(html: str, tag_names: list, lang: str = 'cs', max_links: int = 5,
                     tag_details: Optional[Dict[str, dict]] = None) -> str:
    """
    Pro každý tag najde první výskyt v článku a obalí ho <a> linkem na tag archive.
    Maximálně `max_links` linků na článek (prevence over-optimization).

    `tag_details` = volitelná předpřipravená mapa z fetch_tag_details_map()
    (šetří API cally); pokud chybí, stáhne se zde.
    """
    if not html or not tag_names:
        return html

    linked = 0
    if tag_details is None:
        tag_details = fetch_tag_details_map(tag_names, lang=lang)

    # Seřadit tagy od nejdelších — delší match bere prednost (např. "GTA 6" před "GTA")
    sorted_tags = sorted([t.strip() for t in tag_names if t and t.strip()], key=len, reverse=True)

    for tag_name in sorted_tags:
        if linked >= max_links:
            break

        details = tag_details.get(tag_name)
        if not details:
            continue

        url = _build_tag_url(details['slug'], lang=lang)
        replacement = f'<a href="{url}">{{MATCH}}</a>'

        new_html, replaced = _replace_first_outside_tags(html, tag_name, replacement)
        if replaced:
            html = new_html
            linked += 1
            log.debug("Interní link vložen: '%s' → %s", tag_name, url)

    if linked:
        log.info("Internal linking: vloženo %d tag linků", linked)

    return html


def find_related_posts(tag_ids: list, exclude_id: Optional[int] = None, lang: str = 'cs', limit: int = 3) -> list:
    """
    Najde související posty podle tagů (stejný jazyk, vyloučený current post).
    Vrací list {'id', 'title', 'url', 'featured_media_url'}.
    """
    if not tag_ids:
        return []

    try:
        params = {
            'tags': ','.join(str(t) for t in tag_ids),
            'per_page': limit + 5,  # buffer pokud některé vyloučíme
            '_embed': 'wp:featuredmedia',
            'orderby': 'date',
            'order': 'desc',
        }
        if lang:
            params['lang'] = lang
        if exclude_id:
            params['exclude'] = exclude_id

        resp = _http_get(
            _api_url('posts'),
            headers=_auth_headers(),
            params=params,
            timeout=10,
        )
        if resp.status_code != 200:
            log.warning("find_related_posts: WP vrátilo %d", resp.status_code)
            return []

        posts = resp.json()
        result = []
        for p in posts:
            post_url = p.get('link', '')
            if not _matches_lang_url(post_url, lang):
                continue
            media_url = ''
            embedded = p.get('_embedded', {}).get('wp:featuredmedia', [])
            if embedded and isinstance(embedded, list) and len(embedded) > 0:
                media_url = embedded[0].get('source_url', '')

            result.append({
                'id': p['id'],
                'title': p.get('title', {}).get('rendered', ''),
                'url': post_url,
                'featured_media_url': media_url,
            })
            if len(result) >= limit:
                break
        return result
    except Exception as e:
        log.warning("find_related_posts selhalo: %s", e)
        return []


def build_related_section(related_posts: list, lang: str = 'cs') -> str:
    """
    Postaví HTML sekci "Související články" pro vložení na konec článku.
    """
    if not related_posts:
        return ''

    heading = 'Články s podobným tématem' if lang == 'cs' else 'Articles on similar topics'
    items = []
    for p in related_posts:
        raw_title = p.get('title', '')
        plain_title = html_module.unescape(raw_title)
        safe_title = html_escape(plain_title, quote=False)
        safe_url = html_escape(p.get('url', ''), quote=True)
        img = ''
        if p.get('featured_media_url'):
            alt = html_escape(plain_title, quote=True)
            safe_src = html_escape(p['featured_media_url'], quote=True)
            img = f'<img src="{safe_src}" alt="{alt}" loading="lazy" style="max-width:120px;height:auto;margin-right:12px;vertical-align:middle;"/>'
        items.append(
            f'<li style="margin-bottom:12px;">'
            f'<a href="{safe_url}" style="text-decoration:none;display:flex;align-items:center;">'
            f'{img}'
            f'<span>{safe_title}</span>'
            f'</a></li>'
        )

    # Use h3 (not h2) — h2 collides with article section headings and confuses Google's
    # outline parser. h3 properly nests under the article's h1/h2 hierarchy.
    return (
        f'\n<hr class="wp-block-separator has-alpha-channel-opacity"/>\n'
        f'<h3>{heading}</h3>\n'
        f'<ul style="list-style:none;padding-left:0;">\n'
        + '\n'.join(items)
        + '\n</ul>\n'
    )


def enrich_with_internal_links(html: str, tag_names: list, lang: str = 'cs', exclude_post_id: Optional[int] = None) -> str:
    """
    High-level funkce — udělá obojí v jednom:
    1. Injectne tag linky do textu
    2. Přidá sekci "Související články" na konec
    """
    if not html:
        return html

    # Detaily tagů stáhneme JEDNOU a sdílíme pro oba kroky
    tag_details = fetch_tag_details_map(tag_names, lang=lang)

    # 1) Inline tag linky
    html = inject_tag_links(html, tag_names, lang=lang, tag_details=tag_details)

    # 2) Related articles (potřebujeme tag IDs)
    tag_ids = [d['id'] for d in tag_details.values()]

    if tag_ids:
        related = find_related_posts(tag_ids, exclude_id=exclude_post_id, lang=lang, limit=3)
        if related:
            html += build_related_section(related, lang=lang)

    return html
