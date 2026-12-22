"""Parametry Claude volání, které se liší podle generace modelu.

Moderní modely (Haiku 5.5, Sonnet/Opus 5, Opus 4.7+) vracejí na nedefaultní
temperature HTTP 400 a mají ve výchozím stavu zapnuté přemýšlení: odpověď pak
začíná blokem `thinking` (content[0] není text) a přemýšlení se počítá do
max_tokens. Hloubku přemýšlení řídí `output_config.effort`. Haiku 4.5 naopak
effort odmítá chybou, takže se mu posílá jen temperature jako dřív.

Stejnou logiku má article_writer (_is_modern, _call_api) — tady je vytažená
pro analýzu, dedup a dayreel, které volají Haiku.
"""

import re

_MODERN_MODEL = re.compile(r'-(?:opus|sonnet|haiku|fable|mythos)-5\b|-opus-4-[78]\b')


def is_modern(model: str) -> bool:
    return bool(_MODERN_MODEL.search(model or ''))


def sampling_kwargs(model: str, temperature: float, effort: str = None) -> dict:
    """kwargs pro messages.create/stream: temperature pro staré modely, effort pro moderní.

    Nainstalované SDK 0.76 nezná `output_config` jako pojmenovaný argument, posílá
    se proto syrově v těle requestu (stejně jako v article_writer._call_api).
    """
    if is_modern(model):
        return {"extra_body": {"output_config": {"effort": effort}}} if effort else {}
    return {"temperature": temperature}


def max_tokens_for(model: str, legacy: int, modern: int) -> int:
    """Strop výstupu. U moderních modelů zahrnuje i přemýšlení, proto vyšší."""
    return modern if is_modern(model) else legacy


def response_text(message) -> str:
    """Text odpovědi bez bloků přemýšlení (nesahat na content[0].text)."""
    return "".join(
        b.text for b in message.content if getattr(b, 'type', None) == 'text'
    )


# Jediný zdroj pravdy pro ceník Claude modelů (input, output, cache_read, cache_write $/MTok).
# Pořadí je důležité: specifičtější prefix (`haiku-5`, `opus-5-6`, `sonnet-5-6`, …)
# musí být před obecným `haiku`/`opus`/`sonnet`.
MODEL_PRICING = (
    ('haiku-5', (0.10, 0.50, 0.01, 0.125)),
    ('opus-5-6', (4.00, 20.00, 0.20, 5.00)),
    ('opus-5-5', (4.00, 20.00, 0.20, 5.00)),
    ('sonnet-5-6', (2.00, 10.00, 0.10, 2.50)),
    ('sonnet-5-5', (2.00, 10.00, 0.10, 2.50)),
    ('opus', (5.00, 25.00, 0.50, 6.25)),
    ('sonnet', (3.00, 15.00, 0.30, 3.75)),
    ('haiku', (1.00, 5.00, 0.10, 1.25)),
)


def pricing_for(model: str) -> tuple:
    """Vrátí sazbu (input, output, cache_read, cache_write) v $/MTok pro daný model."""
    m = (model or '').lower()
    for key, rates in MODEL_PRICING:
        if key in m:
            return rates
    return (3.00, 15.00, 0.30, 3.75)


def estimate_cost(usage, model: str) -> tuple:
    """Odhad ceny volání z usage objektu. Vrací (total_cost_usd, cache_read, cache_write)."""
    p_in, p_out, p_cr, p_cw = pricing_for(model)
    raw_cr = getattr(usage, 'cache_read_input_tokens', 0)
    raw_cw = getattr(usage, 'cache_creation_input_tokens', 0)
    cache_read = raw_cr if isinstance(raw_cr, int) else 0
    cache_write = raw_cw if isinstance(raw_cw, int) else 0
    in_tok = getattr(usage, 'input_tokens', 0) or 0
    out_tok = getattr(usage, 'output_tokens', 0) or 0
    total = (
        (in_tok / 1_000_000) * p_in
        + (out_tok / 1_000_000) * p_out
        + (cache_read / 1_000_000) * p_cr
        + (cache_write / 1_000_000) * p_cw
    )
    return total, cache_read, cache_write
