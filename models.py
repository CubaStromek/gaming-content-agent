"""
Pydantic modely pro strukturované výstupy z Claude API.
Fáze 1: Nahrazení regex parsování strukturovanými výstupy (tool_use).
"""

from pydantic import BaseModel, Field, field_validator
from typing import List

# Jediný zdroj pravdy pro povolené status tagy (WP meta gameinfo_status_tag).
# Používá article_writer, publish_pipeline i claude_analyzer.
VALID_STATUS_TAGS = frozenset({
    'news', 'update', 'leak', 'critical', 'success', 'indie', 'review',
    'trailer', 'rumor', 'info', 'finance', 'tema', 'preview',
})

# Podrubriky rubriky Zprávy (CZ, id 9) / News (EN, id 12) na gamefo.cz.
# Klíč = interní slug (vrací ho LLM v article_writer, přijímá --category
# v manual_article), hodnoty = WP category ID. 'en': None = podrubrika
# nemá anglický ekvivalent (článek jde jen do News).
SUBCATEGORY_IDS = {
    'aaa':             {'cs': 100,  'en': 104},
    'indie':           {'cs': 66,   'en': 71},
    'playstation':     {'cs': 184,  'en': 181},
    'microsoft':       {'cs': 399,  'en': 401},
    'nintendo':        {'cs': 421,  'en': 423},
    'valve':           {'cs': 4166, 'en': 607},
    'technologie':     {'cs': 24,   'en': 28},
    'ekonomika':       {'cs': 64,   'en': 82},
    'mimoherni':       {'cs': 54,   'en': 56},
    'cesko-slovensko': {'cs': 33,   'en': None},
}


class Topic(BaseModel):
    """Jedno téma z analýzy herních článků."""
    topic: str = Field(description="Název tématu")
    title: str = Field(description="Navržený český titulek článku")
    angle: str = Field(description="Úhel pohledu - jak téma uchopit")
    context: str = Field(description="2-3 věty kontextu s konkrétními fakty")
    hook: str = Field(description="Hlavní hook pro banner - úderná věta nebo číslo")
    visual: str = Field(description="Vizuální návrh pro banner")
    virality_score: int = Field(ge=1, le=100, description="Hodnocení virality 1-100")
    why_now: str = Field(description="Proč je to aktuální")
    sources: List[str] = Field(description="URL zdrojových článků")
    seo_keywords: str = Field(description="SEO klíčová slova oddělená čárkou")
    game_name: str = Field(default="N/A", description="Anglický název hlavní hry, nebo N/A")
    status_tag: str = Field(default="news", description="Typ článku: news, update, leak, critical, success, indie, review, trailer, rumor, info, finance, tema, preview")

    @field_validator('status_tag', mode='before')
    @classmethod
    def _validate_status_tag(cls, v):
        tag = str(v or 'news').lower().strip()
        return tag if tag in VALID_STATUS_TAGS else 'news'


class AnalysisResult(BaseModel):
    """Výsledek analýzy herních článků od Claude."""
    topics: List[Topic] = Field(description="TOP témata seřazená od nejdůležitějšího")
