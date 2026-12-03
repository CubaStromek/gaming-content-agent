"""Smoke check Claude API — ruční diagnostický skript (NENÍ pytest test).

Volá ostré API (stojí tokeny). Spouštět ručně:
    venv/bin/python scripts/check_api.py
"""
import io
import os
import sys

import anthropic

# Fix pro Windows konzoli
if sys.platform == 'win32':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

# Skript žije ve scripts/ — přidej projektový root do sys.path kvůli `import config`
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import llm_params  # noqa: E402

print("🧪 Test Claude API")
if not config.CLAUDE_API_KEY:
    print("❌ CLAUDE_API_KEY není nastaven v .env")
    sys.exit(1)
print("API klíč: nastaven (hodnota se z bezpečnostních důvodů nevypisuje)")

try:
    client = anthropic.Anthropic(api_key=config.CLAUDE_API_KEY)
    model = config.ANALYSIS_MODEL
    print(f"\n📡 Zkouším základní volání ({model})...")

    message = client.messages.create(
        model=model,
        max_tokens=llm_params.max_tokens_for(model, 50, 200),
        messages=[{
            "role": "user",
            "content": "Odpověz jedním slovem: Funguje to?",
        }],
    )

    print("✅ API funguje!")
    print(f"Odpověď: {llm_params.response_text(message)}")
    print(f"Model: {model}")

except Exception as e:
    print(f"❌ Chyba: {e}", file=sys.stderr)
    sys.exit(1)
