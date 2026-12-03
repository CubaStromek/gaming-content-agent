"""Kontrola herního tématu (`topic_relevance`) — parsování výroku a fail-open."""

from types import SimpleNamespace

import pytest

import topic_relevance

# conftest podvrhuje _llm_is_gaming (žádná živá volání); tady testujeme skutečnou.
_REAL_IS_GAMING = topic_relevance._llm_is_gaming

BINANCE = {'topic': 'Binance vyplácí 3,6 mld. dolarů po hacku', 'title': 'T',
           'game_name': 'N/A', 'context': 'Kryptoburza Binance...'}


class _FakeClient:
    def __init__(self, text=None, exc=None):
        self.prompts = []
        self._text, self._exc = text, exc
        self.messages = self

    def create(self, **kw):
        self.prompts.append(kw['messages'][0]['content'])
        if self._exc:
            raise self._exc
        return SimpleNamespace(content=[
            SimpleNamespace(type='thinking', thinking='VÝROK: NEHERNÍ'),
            SimpleNamespace(type='text', text=self._text),
        ])


@pytest.mark.parametrize('text, expected', [
    ('Kryptoburza nemá vazbu na hry.\nVÝROK: NEHERNÍ', False),
    ('Kryptoburza nemá vazbu na hry.\nVÝROK: NEHERNI', False),
    ('Jde o herní studio.\nVÝROK: HERNÍ', True),
    # Úvaha slovo „neherní" zmiňuje, závazný je poslední výrok.
    ('Není to neherní téma, jde o Steam.\nVÝROK: HERNÍ', True),
    ('Nejdřív VÝROK: HERNÍ, ale ne.\nVÝROK: NEHERNÍ', False),
    ('**VÝROK:** NEHERNÍ', False),
    ('VÝROK: **NEHERNÍ**', False),
    ('Kryptoburza bez závěrečného verdiktu.', True),  # chybějící výrok → fail-open
])
def test_verdict_parsing(text, expected):
    is_gaming, _ = _REAL_IS_GAMING(_FakeClient(text), BINANCE)
    assert is_gaming is expected


def test_thinking_block_is_ignored():
    """Výrok se čte jen z textových bloků, ne z přemýšlení."""
    is_gaming, reason = _REAL_IS_GAMING(_FakeClient('Jde o hru.\nVÝROK: HERNÍ'), BINANCE)
    assert is_gaming is True
    assert reason == 'Jde o hru.'


def test_api_error_fails_open():
    is_gaming, _ = _REAL_IS_GAMING(_FakeClient(exc=RuntimeError('529 overloaded')), BINANCE)
    assert is_gaming is True


def test_prompt_contains_topic_and_context():
    client = _FakeClient('VÝROK: HERNÍ')
    _REAL_IS_GAMING(client, BINANCE)
    assert 'Binance vyplácí' in client.prompts[0]
    assert 'Kryptoburza Binance' in client.prompts[0]


def test_iter_passes_rejected_with_reason(monkeypatch):
    monkeypatch.setattr(topic_relevance, '_llm_is_gaming',
                        lambda c, t: (t['topic'] != 'Binance', 'krypto'))
    monkeypatch.setattr('anthropic.Anthropic', lambda **kw: object())
    rejected = []

    out = list(topic_relevance.iter_gaming_topics(
        [{'topic': 'Binance'}, {'topic': 'Silksong'}], on_rejected=rejected.append))

    assert [t['topic'] for t in out] == ['Silksong']
    assert rejected == [{'topic': 'Binance', '_relevance_reason': 'krypto'}]


def test_iter_empty_creates_no_client(monkeypatch):
    def _boom(**kw):
        raise AssertionError('klient se nemá vytvářet')
    monkeypatch.setattr('anthropic.Anthropic', _boom)
    assert list(topic_relevance.iter_gaming_topics([])) == []
