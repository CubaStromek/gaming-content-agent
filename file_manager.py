"""
File Manager pro Gaming Content Agent
Spravuje ukládání souborů do strukturovaných složek
"""

import os
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from logger import setup_logger

log = setup_logger(__name__)

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
_RUN_DIR_RE = re.compile(r'^\d{8}_\d{6}$')


def create_run_directory() -> str:
    """
    Vytvoří složku pro aktuální běh agenta (vždy pod kořenem projektu).

    Returns:
        Cesta ke složce pro tento běh
    """
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    # Složka pro tento běh (timestamp)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    run_dir = OUTPUT_DIR / timestamp
    run_dir.mkdir(exist_ok=True)

    return str(run_dir)


def cleanup_old_outputs(retention_days: int = 30) -> dict:
    """Smaže staré run složky (YYYYMMDD_HHMMSS) a FB obrázky starší než `retention_days`.

    Nezasahuje do `dayreels/` ani jiných uživatelských složek (rendery jsou nedotknutelné).
    `retention_days <= 0` úklid vypne.
    """
    removed = {'run_dirs': 0, 'fb_images': 0}
    if not retention_days or retention_days <= 0 or not OUTPUT_DIR.is_dir():
        return removed

    cutoff = datetime.now() - timedelta(days=retention_days)
    cutoff_ts = cutoff.timestamp()

    for entry in OUTPUT_DIR.iterdir():
        if entry.is_dir() and _RUN_DIR_RE.match(entry.name):
            try:
                dir_dt = datetime.strptime(entry.name, '%Y%m%d_%H%M%S')
            except ValueError:
                continue
            if dir_dt < cutoff:
                try:
                    shutil.rmtree(entry)
                    removed['run_dirs'] += 1
                except OSError as e:
                    log.warning("Nelze smazat starou run složku %s: %s", entry.name, e)

    fb_dir = OUTPUT_DIR / "fb-posts"
    if fb_dir.is_dir():
        for img in fb_dir.iterdir():
            if not img.is_file():
                continue
            try:
                if img.stat().st_mtime < cutoff_ts:
                    img.unlink()
                    removed['fb_images'] += 1
            except OSError as e:
                log.warning("Nelze smazat starý FB obrázek %s: %s", img.name, e)

    if removed['run_dirs'] or removed['fb_images']:
        log.info("Úklid output/: smazáno %d starých run složek, %d FB obrázků (>%d dní)",
                 removed['run_dirs'], removed['fb_images'], retention_days)
    return removed


def get_filepath(run_dir: str, filename: str) -> str:
    """
    Vytvoří cestu k souboru v run directory

    Args:
        run_dir: Cesta ke složce běhu
        filename: Název souboru

    Returns:
        Úplná cesta k souboru
    """
    return os.path.join(run_dir, filename)


def save_report(analysis: str, stats: dict, run_dir: str, articles: list = None) -> str:
    """
    Uloží report do souboru

    Args:
        analysis: Analýza od Claude
        stats: Statistiky
        run_dir: Složka, kam uložit
        articles: Seznam všech článků (pro sekci "ostatní články")

    Returns:
        Cesta k souboru nebo None při chybě
    """
    import re

    filename = os.path.join(run_dir, "report.txt")

    # Extrahuj URL použité v analýze
    url_pattern = r'https?://[^\s<>"\')\]]+[^\s<>"\')\].,]'
    used_urls = set(re.findall(url_pattern, analysis))

    # Získej všechny články a najdi ty, které nebyly použity
    all_articles = articles or []
    remaining_articles = [
        article for article in all_articles
        if article.get('link', '') not in used_urls
    ]

    # Seřaď zbylé články podle zdroje
    remaining_articles.sort(key=lambda x: (x.get('source', ''), x.get('title', '')))

    # Formátování zbylých článků
    remaining_section = ""
    if remaining_articles:
        remaining_section = f"""

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📋 OSTATNÍ ČLÁNKY ({len(remaining_articles)} článků nebylo vybráno do TOP témat)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

"""
        current_source = None
        for article in remaining_articles:
            source = article.get('source', 'Neznámý')
            if source != current_source:
                if current_source is not None:
                    remaining_section += "\n"
                remaining_section += f"▸ {source}\n"
                remaining_section += "─" * 40 + "\n"
                current_source = source

            title = article.get('title', 'Bez názvu')
            link = article.get('link', '')
            remaining_section += f"  • {title}\n"
            remaining_section += f"    {link}\n"

    content = f"""Gaming Content Agent - Report
Datum: {datetime.now().strftime('%d.%m.%Y %H:%M')}

STATISTIKY:
Analyzováno článků: {stats.get('total_articles', 0)}
Zdroje: {', '.join(stats.get('sources', {}).keys())}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🏆 TOP TÉMATA
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

{analysis}
{remaining_section}"""

    try:
        with open(filename, 'w', encoding='utf-8') as f:
            f.write(content)
        log.info("💾 Report uložen do: %s", filename)
        return filename
    except Exception as e:
        log.error("❌ Chyba při ukládání reportu: %s", e)
        return None
