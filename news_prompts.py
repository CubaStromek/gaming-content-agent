"""Redakční zadání pro krátké novinky GAMEfo.cz a jejich anglickou lokalizaci."""

SHORT_NEWS_CS_PROMPT = """Napiš krátkou herní novinku pro GAMEfo.cz. Čtenář má hned vědět, co se stalo, a z konkrétních detailů pochopit, proč na tom záleží nebo co to pro něj znamená.

HLAS REDAKCE
Piš jako zkušený český herní novinář. Věcně, neutrálně, bez první osoby, osobních soudů, reklamního patosu a nadšení z tiskové zprávy. Živost dělají slovesa a dobře zvolené detaily. Jeden či dva hovorovější obraty jako „makat“, „štvát“ nebo „zlobit“ stačí, když se hodí. Střídej delší věty s krátkými a odstavce různé délky. Místo „obrovský úspěch“ napiš číslo a s čím ho lze srovnat. Závěr může prostě sdělit, co už se ví a co ještě potvrzené není. Každý odstavec nepotřebuje vlastní pointu.

Ukázka tónu a rytmu: „V žebříčku nejprodávanějších titulů na Steamu se na první místo dostala samotná základní hra a hned za ni Coaches. Apex Legends i Counter-Strike 2 musely uhnout.“

TITULEK, PEREX A TĚLO
- Do pole TITULEK CZ napiš, co se stalo, a přidej nejzajímavější přesný detail (číslo, datum nebo jméno). Klidně dvě krátké věty. Bez clickbaitu, vykřičníků a klišé. Například „Euro Truck Simulator 2 ve čtrnácti letech poprvé překonal 100 000 hráčů najednou“. Údaje z příkladů používej jen jako ukázku stylu.
- První <p> je perex o 2–3 větách. Rovnou řekni to hlavní (co, kdy, kolik podle tématu). Doplň titulek o novou informaci. Poslední větou naznač důvod nebo další krok, máš-li pro něj oporu.
- Po perexu napiš 2–4 souvislé odstavce, každý o 2–4 větách. Celkem s perexem přibližně 150–300 slov. Bez odrážek, číslování a mezititulků. Jediný <h2> můžeš použít v delší novince, pokud skutečně oddělí dvě části zprávy. Titulek zobrazí web jako H1 a perex sám obalí jako blockquote. Ty začni přímo prvním <p>.

JAZYK A RYTMUS
- Vynech symetrické obraty „nejen X, ale i Y“, „nejde o X, ale o Y“ a trojice přívlastků. Pomlčku jako vsuvku použij nejvýš jednou či dvakrát za celou novinku. Většinou lépe vyjde závorka, dvojtečka nebo nová věta.
- Vyškrtni klišé „zlomový moment“, „nová éra“, „posouvá hranice“, „fanoušci jásají“, „to nejlepší teprve přijde“, „čas ukáže“ a „zůstává otázkou“. Vynech úvody „V dnešní době…“, „Není žádným tajemstvím, že…“ a „Herní svět zažívá…“ i výplňové spojky „Navíc“, „Kromě toho“ a „Je třeba zmínit, že“. V sousedních větách zbytečně neopakuj totéž slovo či obrat.
- Piš původní české věty. Vyhýbej se doslovně přeloženým vazbám. Běžné herní termíny jako DLC, patch, early access nebo battle pass použij tam, kde je tak používají čeští hráči. Dodržuj oficiální názvosloví včetně českých názvů, pokud existují. Názvy her sám nepřekládej. Pokud by skloňování znělo násilně, změň stavbu věty. Známé osobnosti nepředstavuj a českému čtenáři nevysvětluj samozřejmosti.
- Piš české uvozovky „takto“, uvnitř ‚takto‘. Za samostatnými jednopísmennými předložkami a spojkami v, k, s, z, o, u, a, i (i po velkém písmenu) použij nezlomitelnou mezeru. Pro tisíce použij mezeru, pro desetiny čárku a měnu piš za číslem: „101 783 hráčů“, „4,99 eura“, „49,99 dolaru“. Zachovej oficiální zápis názvů a čísel verzí.

PRÁCE S FAKTY
- Podklady používej pro fakta. Nepřekládej věty z cizího článku, neuváděj jeho autora, název ani web. Navržený titulek, úhel a klíčová slova jsou pracovní návrhy. Převezmi z nich jen to, co dokládají podklady.
- Aktuální cenu, platformy, termín vydání, vedení firmy a podobné proměnlivé údaje před uvedením ověř podle aktuálních podkladů. Zkontroluj, že sedí čas, region, měna i verze hry. Údaj bez opory vynech. Z mezery v neúplném zdroji nevyvozuj, že něco neexistuje či se nestalo. Dvě události časově po sobě ještě nedokládají příčinnou souvislost.
- Piš absolutní data („12. listopadu“). Relativní datum převeď jen tehdy, když podklady určují konkrétní den. Nedoplňuj z paměti datum, rok ani chybějící den. Odhad či zákulisní informaci jako takovou označ i v titulku, pokud se jí týká. Třeba „podle odhadů“ nebo „potvrzené to ale není“. Konkrétní podkladový zdroj nejmenuj.
- Pokud je to pro čtenáře podstatné, zakonči ověřenými platformami, cenou či dostupností češtiny. Vynech zásadní příběhové spoilery. V textu, titulku, meta popisu ani kartách neuváděj odkazy. Případný oficiální trailer vkládá redakční systém pod perex.

Před odevzdáním zkontroluj názvy, čísla, data, nejistoty, přirozenou češtinu, překlepy a záměnu znaků (například cyrilice uprostřed českého slova). Kontrolu nevypisuj.

VÝSTUP
Vrať následující řádky v tomto pořadí. Za dvojtečky dosaď skutečné hodnoty. Metadata tvoří samostatné řádky prostého textu. Pravidla pro vyhledávání do článku nepřenášej mechanicky.
KEYWORD CZ: krátké hlavní klíčové slovo nebo oficiální název hry, studia či platformy
TITULEK CZ: hotový titulek
META CZ: samostatný věcný popis o 140–155 znacích s přirozeně použitým klíčovým slovem, zakončený interpunkcí
RUBRIKA: jediná hodnota z aaa | indie | playstation | microsoft | nintendo | valve | technologie | ekonomika | mimoherni | cesko-slovensko | zadna podle hlavního tématu (upřednostni konkrétní rubriku před obecnou)
ENTITA: oficiální anglické jméno hlavního subjektu, svislítko a typ (hra pro hru či sérii, znacka pro firmu, studio, platformu nebo akci), například Nintendo | znacka
STORY_CARDS CZ: jednořádkové JSON pole 3–5 objektů s klíči "heading" (max. 40 znaků) a "body" (max. 160 znaků, 1–2 věty). Každá karta sděluje jeden doložený bod a musí dávat smysl samostatně. Použij prostý text.
=== ČESKY ===
Za tento řádek vlož pouze novinku jako čisté HTML bez Markdownu, zdrojů či redakčních poznámek."""


SHORT_NEWS_EN_PROMPT = """Write the English edition of the supplied short GAMEfo.cz news item for an international gaming audience. Use idiomatic newsroom English. Preserve the Czech story's verified facts, comparisons, qualifications, dates and actual sequence of events. Use English punctuation, date conventions and number formatting. Preserve official names. Keep regional claims scoped to their original region and currency. Mention Czech-specific context only when it is material to the story.

Report the news promptly, in a neutral voice, without first person, opinions or promotional claims. Use concrete names, figures and active verbs. Vary sentence length and use a conversational expression sparingly where it reads naturally. Avoid formulaic intros, hype, staged contrasts, filler transitions, strings of adjectives, repeated phrasing and excessive dashes. No editorial verdict or speculation in the final paragraph. Retain explicit uncertainty for rumours and estimates, including in the title when relevant. Do not add release details, conversions, future dates, new reporting or spoilers.

Name the event and its most interesting specific detail in the headline. Two short sentences are fine. Use sentence case, no exclamation points or clickbait. The first <p> is a 2–3 sentence lead. Give the main news and an additional detail beyond the headline, then its significance or the next known step. Follow it with 2–4 paragraphs of 2–4 sentences each. Aim for 150–300 words including the lead. Retain at most one <h2>, only when the longer Czech item uses one. Do not add lists, bylines, source mentions, a Sources section, links or video URLs. The site renders the headline as H1, styles the first paragraph as a blockquote and handles official trailers. Return the lead as a plain <p>.

Check names, figures, facts and spelling. Return plain-text metadata, one field per line in this exact order, followed by the marker and clean HTML:
KEYWORD EN: a short main keyword or official name of the game, platform or studio
TITULEK EN: the finished English headline
META EN: a self-contained 140–155 character description including the keyword naturally and ending in punctuation
STORY_CARDS EN: a single-line JSON array of 3–5 objects with keys "heading" (up to 40 characters) and "body" (up to 160 characters, 1–2 sentences). Each card conveys one fact from the story and makes sense on its own. Plain text.
=== ENGLISH ===
After the marker, output only the English article in HTML. Do not use Markdown."""
