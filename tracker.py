#!/usr/bin/env python3
"""Sběrač 24hodinové akce ze žluté lišty na lidl.cz.

Použití:
    python tracker.py              # stáhne web, vytáhne akci, uloží do SQLite
    python tracker.py --render     # totéž, ale přes prohlížeč (Playwright), když lišta není ve statickém HTML
    python tracker.py reparse      # znovu projde uložené HTML (po úpravě extrakce / selektoru)
    python tracker.py show         # vypíše posledních 15 záznamů

Do databáze se vždy ukládá i surové HTML začátku stránky, takže když se
extrakce časem vylepší, dá se celá historie přepočítat příkazem `reparse`.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import re
import sqlite3
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

URL = "https://www.lidl.cz/"
TZ = ZoneInfo("Europe/Prague")
DB_PATH = Path(__file__).parent / "data" / "lidl_promos.sqlite"

# Pokud heuristika netrefí správný prvek, otevřete lidl.cz, v DevTools (F12)
# klikněte pravým na žlutou lištu -> Inspect a sem vložte CSS selektor, např. "div.promo-bar".
# Potom spusťte `python tracker.py reparse`.
SELECTOR: str | None = None

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36",
    "Accept-Language": "cs-CZ,cs;q=0.9",
    "Accept": "text/html,application/xhtml+xml",
}

# (název kategorie, začátky slov bez diakritiky)
CATEGORIES = [
    ("Móda a doplňky", ["obleceni", "moda", "boty", "pradlo", "doplnky", "textil"]),
    ("Elektronika", ["elektro", "televiz", "telefon", "notebook", "spotrebic", "chytr"]),
    ("Zahrada", ["zahrad", "grill", "rostlin"]),
    ("Dům a domácnost", ["domacnost", "kuchyn", "nadob", "bydleni", "nabytek"]),
    ("Hračky a děti", ["hracky", "hracka", "lego", "detsk", "deti", "miminka"]),
    ("Sport a outdoor", ["sport", "kolo", "fitness", "outdoor", "turist"]),
    ("Nářadí a dílna", ["naradi", "parkside", "dilna"]),
    ("Potraviny a nápoje", ["potravin", "vino", "maso", "cokolad", "napoj", "pivo", "kava"]),
    ("Drogerie a kosmetika", ["kosmet", "drogeri", "pece", "parfem"]),
    ("Dárky a Vánoce", ["darek", "darky", "vanoc", "x-mas", "xmas"]),
]

PROMO_HINT = re.compile(r"\b(jen dnes|dnes|24\s*h\w*|kod\w*|kód\w*|sleva|slevy|akce)\b", re.I)
# Dělicí slovo mezi dlouhodobou (sezónní) a denní akcí: "... a navíc ještě dnes sleva 25 % ..."
DAILY_SPLIT = re.compile(r"(?:\b(?:a\s+)?navíc\s+)?(?:\b(?:jen|ještě|pouze|už)\s+)?\bdnes\b", re.I)
DAILY_ANY = re.compile(DAILY_SPLIT.pattern + r"|\bdo půlnoci\b|\b24\s*hod\w*", re.I)
KC = re.compile(r"(\d[\d\s\u00a0.]*?)\s?(?:Kč|CZK)", re.I)
FREE_SHIPPING = re.compile(
    r"(?:doprav\w*|doru[čc]en\w*|poštovn\w*)\s+(?:\w+\s+){0,2}zdarma|zdarma\s+(?:doprav|doru)", re.I
)


def strip_diacritics(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").lower()


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def descend(el, pat, minlen):
    """Sestoupí z velkého kontejneru k nejmenšímu prvku, který nese celou akci (ne celé menu)."""
    while True:
        t = clean(el.get_text(" ", strip=True))
        kids = []
        for k in el.find_all(True, recursive=False):
            kt = clean(k.get_text(" ", strip=True))
            if minlen <= len(kt) <= 250 and pat.search(kt):
                kids.append((k, kt))
        if len(kids) == 1 and len(kids[0][1]) >= 0.5 * len(t):
            el = kids[0][0]
        else:
            return el


def find_first(body, pat, minlen, limit=700):
    for el in body.find_all(True, limit=limit):
        t = clean(el.get_text(" ", strip=True))
        if minlen <= len(t) <= 250 and pat.search(t):
            return descend(el, pat, minlen)
    return None


def split_bar(text: str) -> tuple[str, str]:
    """-> (dlouhodobá/sezónní část, denní část)."""
    m = DAILY_SPLIT.search(text)
    if m:
        daily = re.sub(r"^(?:a\s+)?navíc\s+", "", text[m.start():], flags=re.I).strip()
        return text[: m.start()].strip(" |,;–-"), daily
    if DAILY_ANY.search(text):
        return "", text
    return text.strip(" |,;–-"), ""


def category_of(daily: str, link: str) -> str:
    slug = ""
    m = re.search(r"/c/([^/]+)", urlparse(link).path if link else "")
    if m:
        slug = m.group(1).replace("-", " ")

    def match(text: str) -> str | None:
        t = strip_diacritics(text)
        for name, stems in CATEGORIES:
            if any(re.search(r"\b" + re.escape(stem), t) for stem in stems):
                return name
        return None

    return match(daily) or match(slug) or (slug.capitalize() if slug else "Jiné")


def parse_offer(daily: str, link: str = "") -> dict:
    """Z denní části vyčte typ akce, částky, kód a vytvoří 'offer_key' (podle něj se hledají opakování)."""
    out = dict(offer_type="", offer_key="", discount_pct=None, discount_czk=None, min_purchase_czk=None,
               free_shipping=0, code="", category="")
    if not daily:
        return out
    pct = re.search(r"(\d{1,2})\s?%", daily)
    amounts, min_purchase = [], None
    for m in KC.finditer(daily):
        val = int(re.sub(r"\D", "", m.group(1)) or 0)
        if re.search(r"(?:nad|od|min\.?|alespoň)\s*$", daily[: m.start()], re.I):
            min_purchase = min_purchase or val
        else:
            amounts.append(val)
    ship = bool(FREE_SHIPPING.search(daily))
    code = re.search(r"(?:kód(?:em)?|kod(?:em)?|code)\s*[:\-]?\s*([A-Za-z0-9]{3,20})", daily, re.I)

    parts, types = [], []
    if pct:
        out["discount_pct"] = int(pct.group(1))
        out["category"] = category_of(daily, link)
        parts.append(f"Sleva % | {out['category']}")
        types.append("pct")
    elif amounts:
        out["discount_czk"], out["min_purchase_czk"] = amounts[0], min_purchase
        parts.append(f"Sleva {amounts[0]} Kč" + (f" od {min_purchase} Kč" if min_purchase else ""))
        types.append("czk")
    if ship:
        out["free_shipping"] = 1
        parts.append("Doprava zdarma")
        types.append("ship")
    out["offer_type"] = "+".join(types) or "jiná"
    out["offer_key"] = " + ".join(parts) or "Jiná denní akce"
    if code and not code.group(1).islower():
        out["code"] = code.group(1)
    return out


def extract(html: str, selector: str | None = None) -> dict:
    """Vytáhne z HTML lištu a rozdělí ji na dlouhodobou a denní akci."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    body = soup.body or soup
    top_text = body.get_text(" ", strip=True)[:500]

    empty = dict(promo_text="", long_term_text="", daily_text="", link="", top_text=top_text,
                 **parse_offer(""))
    node = soup.select_one(selector) if selector else find_first(body, PROMO_HINT, 15)
    if node is None:
        return empty

    text = clean(node.get_text(" ", strip=True))
    link_el = node if node.name == "a" else node.find("a", href=True) or node.find_parent("a", href=True)

    # Denní akce může být v liště jako samostatný prvek -> dohledat a připojit.
    if not selector and not DAILY_ANY.search(text):
        d_el = find_first(body, DAILY_ANY, 8)
        if d_el is not None:
            d_text = clean(d_el.get_text(" ", strip=True))
            if d_text not in text:
                text = f"{text} | {d_text}"
                link_el = d_el if d_el.name == "a" else d_el.find("a", href=True) or link_el

    link = urljoin(URL, link_el["href"]) if link_el is not None and link_el.get("href") else ""
    long_term, daily = split_bar(text)
    return dict(promo_text=text, long_term_text=long_term, daily_text=daily, link=link, top_text=top_text,
                **parse_offer(daily, link))


# ---------------------------------------------------------------- úložiště
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at TEXT NOT NULL,          -- ISO čas, Europe/Prague
    local_date TEXT NOT NULL,          -- YYYY-MM-DD, Europe/Prague
    promo_text TEXT NOT NULL,          -- celý text lišty
    long_term_text TEXT,               -- dlouhodobá / sezónní část (např. X-MAS Deals)
    daily_text TEXT,                   -- denní 24h část
    offer_type TEXT,                   -- pct / czk / ship / kombinace / jiná
    offer_key TEXT,                    -- normalizovaný typ denní akce, podle něj se hledají opakování
    link TEXT,
    code TEXT,
    discount_pct INTEGER,
    discount_czk INTEGER,
    min_purchase_czk INTEGER,
    free_shipping INTEGER,
    category TEXT,
    top_text TEXT,                     -- prvních 500 znaků viditelného textu (pro ladění)
    html_gz BLOB,                      -- začátek HTML stránky, gzip (pro reparse)
    html_sha TEXT,
    UNIQUE (local_date, promo_text, link)
);
"""
FIELDS = ["promo_text", "long_term_text", "daily_text", "offer_type", "offer_key", "link", "code",
          "discount_pct", "discount_czk", "min_purchase_czk", "free_shipping", "category", "top_text"]


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    have = {r[1] for r in con.execute("PRAGMA table_info(snapshots)")}
    for col in FIELDS:  # migrace starších databází
        if col not in have:
            con.execute(f"ALTER TABLE snapshots ADD COLUMN {col}")
    return con


def save(con: sqlite3.Connection, html: str, info: dict, now: datetime | None = None) -> bool:
    now = now or datetime.now(TZ)
    body_start = max(html.lower().find("<body"), 0)
    chunk = html[body_start: body_start + 60000]
    cols = ["fetched_at", "local_date"] + FIELDS + ["html_gz", "html_sha"]
    vals = [now.isoformat(timespec="seconds"), now.date().isoformat()] + [info[f] for f in FIELDS] + [
        gzip.compress(chunk.encode("utf-8")), hashlib.sha1(chunk.encode("utf-8")).hexdigest()]
    cur = con.execute(
        f"INSERT OR IGNORE INTO snapshots ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
    con.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------- stahování
def fetch_static() -> str:
    r = requests.get(URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.text


def fetch_rendered() -> str:
    from playwright.sync_api import sync_playwright  # import až tady, je to volitelná závislost

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(locale="cs-CZ", user_agent=HEADERS["User-Agent"])
        page.goto(URL, wait_until="networkidle", timeout=60000)
        html = page.content()
        browser.close()
    return html


def cmd_run(render: bool) -> int:
    try:
        html = fetch_rendered() if render else fetch_static()
    except Exception as e:  # noqa: BLE001
        print(f"CHYBA při stahování: {e}", file=sys.stderr)
        return 1

    info = extract(html, SELECTOR)
    if not info["promo_text"] and not render:
        try:
            print("Lišta ve statickém HTML nenalezena, zkouším prohlížeč…")
            html = fetch_rendered()
            info = extract(html, SELECTOR)
        except Exception as e:  # noqa: BLE001
            print(f"Prohlížeč nelze použít ({e}). Nainstalujte: pip install playwright && playwright install chromium",
                  file=sys.stderr)

    con = connect()
    new = save(con, html, info)
    if not info["promo_text"]:
        print("VAROVÁNÍ: akční lišta nenalezena. Uloženo HTML + začátek textu stránky pro ladění:", file=sys.stderr)
        print("  ", info["top_text"][:200], file=sys.stderr)
        return 2
    print("Uloženo." if new else "Beze změny (už evidováno).")
    print(f"  Dlouhodobá akce: {info['long_term_text'] or '-'}")
    print(f"  Denní akce:      {info['daily_text'] or '(nenalezena - viz README, kapitola Když lišta nesedí)'}")
    print(f"  Typ: {info['offer_key'] or '-'}   Kód: {info['code'] or '-'}")
    return 0


def cmd_reparse() -> int:
    con = connect()
    rows = con.execute("SELECT id, html_gz FROM snapshots WHERE html_gz IS NOT NULL").fetchall()
    changed = 0
    for sid, blob in rows:
        info = extract(gzip.decompress(blob).decode("utf-8"), SELECTOR)
        try:
            con.execute(f"UPDATE snapshots SET {', '.join(f + '=?' for f in FIELDS)} WHERE id=?",
                        [info[f] for f in FIELDS] + [sid])
            changed += 1
        except sqlite3.IntegrityError:  # po přepočtu vznikl duplikát
            con.execute("DELETE FROM snapshots WHERE id=?", (sid,))
    con.commit()
    print(f"Přepočteno záznamů: {changed}")
    return 0


def cmd_show() -> int:
    con = connect()
    for d, t, cat, txt in con.execute(
        "SELECT local_date, substr(fetched_at, 12, 5), offer_key, daily_text FROM snapshots ORDER BY id DESC LIMIT 15"
    ):
        print(f"{d} {t}  [{cat}]  {txt[:110]}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="run", choices=["run", "reparse", "show"])
    ap.add_argument("--render", action="store_true", help="použít prohlížeč (Playwright)")
    args = ap.parse_args()
    return {"run": lambda: cmd_run(args.render), "reparse": cmd_reparse, "show": cmd_show}[args.command]()


if __name__ == "__main__":
    sys.exit(main())
