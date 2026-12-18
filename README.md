# Lidl.cz – sledování 24hodinových akcí

Každý den si stáhne žlutou lištu z lidl.cz a uloží ji do databáze. Lištu rozdělí na **dlouhodobou/sezónní akci** (např. X-MAS Deals) a **denní 24h akci**. U denní akce pozná typ (procentní sleva na kategorii, sleva v Kč při nákupu nad X Kč, doprava zdarma), slevový kód a pak hledá, co se opakuje a kdy se to může vrátit.

## Důležité upozornění

Nástroj vznikl bez přístupu na lidl.cz (síť sandboxu ho blokovala), takže **extrakce lišty nebyla ověřena na živém webu**, jen na vzorovém HTML. Při prvním spuštění zkontrolujte, že `python tracker.py` vypíše správný text. Pokud ne, viz „Když lišta nesedí“.

## Rychlý start

```bash
pip install requests beautifulsoup4
python tracker.py          # sebere dnešní akci
python tracker.py show     # posledních 15 záznamů
python analyze.py          # report + předpověď
python analyze.py --csv promos.csv   # export pro Excel
python -m unittest discover -s tests # testy
```

## Automatický denní běh

**A) GitHub Actions** (nic nemusí běžet u vás): nahrajte složku do nového GitHub repozitáře. Workflow `.github/workflows/daily.yml` běží 1× denně (04:00 UTC, tj. 5:00 v zimě / 6:00 v létě) a commituje `data/lidl_promos.sqlite` i `data/promos.csv`. Pokud Lidl blokuje IP adresy GitHubu (403), použijte variantu B.

**B) Vlastní počítač / Raspberry Pi / NAS** – cron:

```
0 5 * * *  cd /cesta/k/lidl-tracker && python3 tracker.py >> data/run.log 2>&1
```

Ve Windows: Plánovač úloh, akce `python tracker.py`, spouštět denně.

Chcete-li zjistit, v kolik hodin se akce přepíná, přidejte do cronu víc časů. Duplicity se ignorují.

## Když lišta nesedí

1. `python tracker.py` skončí s varováním a vypíše začátek textu stránky.
2. Lišta může být doplněná JavaScriptem: `pip install playwright && playwright install chromium`, pak `python tracker.py --render`. (Bez `--render` se prohlížeč zkusí automaticky, když je nainstalovaný.)
3. Pokud heuristika vybere špatný prvek: na lidl.cz F12 → pravý klik na žlutou lištu → Inspect → zkopírujte CSS selektor do `SELECTOR` na začátku `tracker.py` a spusťte `python tracker.py reparse`. Přepočítá se celá historie z uloženého HTML, nic se neztratí.

## Jak funguje predikce

Každý den se zapíše kategorie akce (móda, elektronika, zahrada…, odvozená z textu a odkazu), sleva v % a kód. Analýza testuje čtyři hypotézy:

| hypotéza | co předpokládá |
|---|---|
| nejčastější akce | základ, se kterým se vše srovnává |
| stejný den v týdnu | „v pátek bývá vždy X“ |
| stejný den v měsíci | akce navázané na kalendář |
| cyklus | „dnes = to, co bylo před N dny“, N se hledá automaticky (2–60) |

Každá se zpětně otestuje (pro každý den se předpovídá jen z dat před ním). **Vzorec se prohlásí za nalezený jen tehdy, když překoná základ o 15+ procentních bodů a trefí aspoň polovinu dní.** Jinak report řekne, že vzorec není, místo aby předpovídal šum.

- Pod 28 dní dat se nepredikuje vůbec; rozumné je 2–3 měsíce.
- Sezónní výjimky (Black Friday, Vánoce) cyklus rozbijí; mezi nimi se může vrátit.
- Pokud je rozvrh řízený skladem nebo marketingem, žádný vzorec nemusí existovat. I to je užitečný výsledek.

## Soubory

- `tracker.py` – sběr a ukládání (SQLite, včetně surového HTML pro pozdější přepočet)
- `analyze.py` – report, statistiky, test vzorců, předpověď, CSV export
- `data/lidl_promos.sqlite` – databáze
- `data/report.txt` – hotový report a předpověď (aktualizuje se po každém běhu)
- `data/promos.csv` – celá historie pro Excel
- `tests/` – testy extrakce a detekce vzorců na syntetických datech

Respektujte web: nástroj stahuje titulní stránku 1–3× denně, víc nepotřebuje.
