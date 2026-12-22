# Gaming Content Agent - Poznámky pro Claude

## PRAVIDLA

- **NIKDY neprovádět `git commit`, `git push`, `eas build`, ani `eas submit` bez výslovného souhlasu uživatele.** Platí i pro amend, force-push, tag push a jakýkoliv deploy na Expo/EAS. Vždy počkat na explicitní pokyn.
- **Verzování:** Při každé změně kódu (WP šablona, appka, skripty) vždy zvýšit číslo verze a zapsat changelog. U WP šablony: `Version` v `style.css` + záznam v `readme.txt` sekci Changelog. U appky: `version` v `app.config.ts`. Nikdy nevytvářet build/ZIP bez aktualizace verze.

---

## Přehled projektu

Automatizovaný systém pro český gaming web GAMEfo.cz. Monitoruje herní weby (~20 RSS feedů, viz `config.RSS_FEEDS` + `custom_feeds.json`), analyzuje trendy přes Claude AI (Haiku 5.5), generuje CZ+EN články a publikuje je na WordPress.

```
RSS Feeds → rss_scraper.py → claude_analyzer.py → topic_relevance / topic_dedup
                                                        ↓
                             article_writer.py → publish_pipeline.py → WordPress + Social
                                                        ↓
                             SQLite (data/gamefo.db) + output/ → web_app.py (Flask :5000)
```

- **Spuštění:** `python auto_publish.py` (autopublish), `python main.py` (report), nebo `python web_app.py` (web UI, v1.2)
- **Deduplikace a historie:** SQLite `data/gamefo.db` (`processed_articles`, `publish_log`, `feed_health`, `social_posts`, `cleanup_log`) — čistí po 30 dnech
- **Modely:** analýza, relevance a dedup Haiku 5.5 (parametry a centrální ceník v `llm_params.py`) · český článek Opus 5.6 (`ARTICLE_MODEL`, `effort=low`) · anglická lokalizace Sonnet 5.6 (`TRANSLATION_MODEL`, `effort=low`); od 22. 12. 2026
- **Náklady:** ~$0.07/článek u krátkých novinek (`short_news`), ~$0.16 u delších analýz (změřeno na CZ Opus 5 + EN Sonnet 4.6, před přechodem na 5.6)

---

## WordPress šablona (wp-theme-gameinfo)

- **Repo:** https://github.com/CubaStromek/gamefo-wordpress-theme (private)
- **Lokální složka:** `/Users/openclaw/AI-Projects/gamefo-wordpress-theme/`
- **Verze:** 1.17.2 | WP 5.0+, PHP 7.4+
- **Text Domain:** gamefo | Textdomain soubor: gameinfo-terminal
- **Terminálový design:** dark/light mode, Inter + Fira Code fonty, Material Symbols ikony

Klíčové soubory: `style.css` (2 068 ř.), `functions.php` (2 479 ř.), `assets/js/main.js` (257 ř.). Detaily vždy číst přímo ze zdrojáků.

### Šablony a MU-Plugins

- `page-about-game.php` — herní profil (two-column layout, timeline, game info sidebar)
- `mu-plugins/gamefo-game-posts.php` — shortcode `[game_posts]` (v2.0.0, Polylang filtering)
- `mu-plugins/gamefo-game-import.php` — admin Pages > Import Game (JSON, CZ/EN)
- `template-parts/content-news-item-compact.php` — kompaktní news item pro game page shortcode

### Export ZIP souborů

**NEPOUŽÍVEJ PowerShell `Compress-Archive`** — backslash cesty nefungují na Linux serverech.

**Kořenová složka v ZIPu musí být `gamefo-wordpress-theme/`** — tedy shodná s adresářem, ve kterém téma běží na produkci. NE `GAMEfo/` a NE název s verzí.

Důvod (naraženo 11. 5. 2026): WP rozbaluje ZIP do složky podle jejího názvu. Jiný název = **nový theme slug** = `theme_mods` se uloží pod jiným klíčem = **ztráta všech nastavení Customizeru** (featured sloty per jazyk, FB/YT URL…). Stabilní slug je zachová napříč updaty.

**Nejdřív zacommitovat, pak buildit.** ZIP se staví z gitu, ne z pracovní složky:

```bash
cd /Users/openclaw/AI-Projects/gamefo-wordpress-theme
git archive --format=zip --prefix=gamefo-wordpress-theme/ -o GAMEfo_2_11_0.zip HEAD
```

`--prefix` zařídí povinnou kořenovou složku, `HEAD` znamená „přesně to, co je zacommitované".

**Proč zrovna takhle** (naraženo 23. 8. 2026): dřívější recept obcházel git a balil pracovní složku přes `os.walk` s ručním seznamem výjimek. Takový seznam je denylist — vyjmenovává, co vynechat, takže **cokoliv nového, co v adresáři přistane, se automaticky veze na hosting**. Takhle se do ZIPů 2.10.0 a 2.10.1 dostalo 5,7 MB ladicích screenshotů (`test-*.jpg`) a ty pak reálně ležely na produkci. `git archive` je naopak allowlist: co není v gitu, se nasadit nemůže.

Druhý zisk: nasazené se rovná zacommitovanému. Se starým receptem šlo nasadit rozpracovanou změnu, která není v žádném commitu — a `git archive <sha>` naopak kdykoliv znovu postaví přesně ten balíček, co běží na produkci.

Vyloučení se řídí dvěma soubory a nic třetího se neudržuje:
- **`.gitignore`** — co sem patří, se do ZIPu nedostane už z principu (dočasné soubory, screenshoty, staré ZIPy, `.vapid-keys.local`).
- **`.gitattributes`** — `export-ignore` pro soubory, které v gitu být mají, ale na hosting nepatří (`MULTILINGUAL-SETUP.md`). Pozor, `git archive` ho čte **z commitu**, takže změna platí až po zacommitování.

Ověřit před uploadem, že ZIP obsahuje jen očekávané soubory a správný kořen:
```bash
unzip -l GAMEfo_2_11_0.zip | head -20
```

A kam téma na produkci reálně ukazuje:
```bash
curl -s https://gamefo.cz/ | grep -oE "wp-content/themes/[^/]+/style\.css[^\"']*"
```

**Mu-pluginy ze ZIPu NEVYHAZOVAT.** Do `/wp-content/mu-plugins/` se přes theme ZIP sice nedostanou (tam chtějí ruční upload přes Webglobe panel), ale `functions.php:15-17` je zároveň načítá `require_once` přímo z adresáře tématu — bez nich produkce spadne na fatal error.

---

## Ruční publikace článku (manual_article.py)

Skript pro publikaci článku na vlastní téma — přeskočí RSS/analýzu a rovnou generuje + publikuje.

**Voláno z Telegram bota** přes `/task napiš článek na GAMEfo o <téma>`.

### Postup při použití

1. **Najdi 2–3 zdrojové články** k tématu (URL anglických herních webů — IGN, PC Gamer, Kotaku atd.)
2. Spusť skript:

```bash
python /Users/openclaw/AI-Projects/gaming-content-agent/manual_article.py \
  --topic "Gothic remake" \
  --game-name "Gothic" \
  --sources "https://ign.com/article1,https://pcgamer.com/article2" \
  --seo-keywords "gothic,remake,rpg" \
  --status-tag news
```

### Parametry

| Parametr | Povinný | Popis |
|----------|---------|-------|
| `--topic` | ano | Popis tématu článku |
| `--sources` | ano | Zdrojové URL oddělené čárkou (min 1, max 5) |
| `--game-name` | ne | Název konkrétní hry pro IGDB/YouTube/SEO (default = `N/A`, tj. bez konkrétní hry — bezpečné pro témata o značkách/platformách). Pro konkrétní hru vždy zadej název, např. `--game-name "Gothic"` |
| `--title` | ne | Vlastní CZ titulek (jinak vygeneruje Claude) |
| `--length` | ne | `short` = novinka 150–300 slov podle `news_prompts.py` (výchozí pro zprávy), `medium` = analýza 700–1000 slov, `long` = 1200–1800 slov (výchozí pro ruční `tema`, `review`, `preview`). |
| `--seo-keywords` | ne | SEO klíčová slova oddělená čárkou |
| `--status-tag` | ne | news, update, leak, critical, success, indie, review, trailer, rumor, info, finance, tema, preview |
| `--category` | ne | Podrubrika Zpráv/News: aaa, indie, playstation, microsoft, nintendo, valve, technologie, ekonomika, mimoherni, cesko-slovensko. Bez zadání vybere Claude automaticky při psaní článku (metadata řádek RUBRIKA); zadaná hodnota LLM klasifikaci přebije. Mapování na WP category ID: `models.SUBCATEGORY_IDS` |

### Pipeline

`Zdroje → WP pre-flight → article_writer (CZ+EN + QA gate) → internal_linking → YouTube embed → IGDB obrázek / brand logo → WordPress publish → FB post obrázky → Social media (X.com, FB)`

### Příklad z Telegramu

Uživatel: `/task napiš článek na GAMEfo o tom, že GTA 6 bylo odloženo na 2027`

Claude Code CLI by měl:
1. Vyhledat 2-3 zdrojové články na webu (WebSearch)
2. Spustit `python manual_article.py --topic "GTA 6 odloženo na 2027" --game-name "GTA 6" --sources "url1,url2" --status-tag critical`

---

## Android appka (APP/)

**Package:** `com.cubastromek.gamefo` | **Config:** `APP/app.config.ts`

### Spuštění na emulátoru (jediný spolehlivý způsob)

```bash
cd "C:\AI\gaming-content-agent\APP"
JAVA_HOME="C:/Program Files/Android/Android Studio/jbr" npx expo run:android --port 8081
```

**JAVA_HOME není v PATH** — musí se nastavit ručně. Appka je custom dev build (ne Expo Go) — `npx expo start` sám o sobě nefunguje, potřebuje deep link od `expo run:android`.

Port konflikt: `netstat -ano | findstr :8081 | findstr LISTENING` → `taskkill //PID <pid> //F` (v Git Bash `//PID`).

---

## Push notifikace: WordPress → Expo → FCM → Android

```
WP publish → gamefo-push-notifications.php → Expo Push API → FCM → zařízení
```

### Credentials (3 kusy)

| Credential | Kde | K čemu |
|------------|-----|--------|
| FCM V1 service account key | expo.dev → Credentials → Android | Expo odesílá přes Firebase |
| Expo access token | WP admin → Settings → Push Notifications | WP → Expo API auth |
| google-services.json | `APP/google-services.json` | Firebase config v appce |

### Gotchas

- **`channelId: "default"` je povinný** v payloadu — bez něj Android 8+ notifikaci tiše zahodí
- **Firebase Cloud Messaging API (V1)** musí být zapnutá v Google Cloud Console
- Push log: WP admin → Settings → Push Notifications → Push Log (posledních 50)
- `InvalidCredentials` = chybí FCM V1 key na expo.dev
- `DeviceNotRegistered` = expirovaný push token

### Klientská strana (APP/)

- `APP/src/services/pushNotifications.ts` — registrace tokenu
- `APP/src/api/gamefo.ts` — POST/DELETE na `/gamefo/v1/devices`
- `APP/src/hooks/usePushNotifications.ts` — hook
- `App.tsx` — notification handler
