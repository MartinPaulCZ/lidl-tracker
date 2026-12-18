#!/usr/bin/env python3
"""Analýza a predikce 24h akcí z lidl.cz.

    python analyze.py                  # report: historie, statistiky, test vzorců, předpověď na 14 dní
    python analyze.py --csv out.csv    # export celé historie do CSV
    python analyze.py --days 30        # kolik dní předpovědi

Predikce je poctivě otestovaná zpětně (walk-forward): pro každý den z minulosti
se předpovídá jen z dat, která existovala před ním. Za "vzorec" se prohlásí jen
to, co výrazně překoná prostý tip "nejčastější akce".
"""
from __future__ import annotations

import argparse
import csv
import sqlite3
import statistics
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

DB_PATH = Path(__file__).parent / "data" / "lidl_promos.sqlite"
WEEKDAYS = ["Po", "Út", "St", "Čt", "Pá", "So", "Ne"]
MIN_DAYS = 28          # méně dní = predikce nemá smysl
MIN_HISTORY = 21       # kolik dní historie před prvním backtest krokem
MAX_PERIOD = 60        # nejdelší hledaný cyklus ve dnech


# ---------------------------------------------------------------- načtení
NO_DAILY = "(bez denní akce)"


def load_days(db: Path = DB_PATH) -> dict[date, dict]:
    """date -> {label, daily, code, long}. Při více snímcích za den platí poslední."""
    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT local_date, offer_key, daily_text, code, long_term_text FROM snapshots "
        "WHERE promo_text != '' ORDER BY fetched_at"
    ).fetchall()
    return {
        date.fromisoformat(d): dict(label=k or NO_DAILY, daily=dt or "", code=c or "", long=lt or "")
        for d, k, dt, c, lt in rows
    }


# ---------------------------------------------------------------- prediktory
# Každý dostane hist (date -> kategorie, jen minulost) a cílový den a vrátí (kategorie, jistota) nebo None.
def p_baseline(hist: dict, d: date):
    if not hist:
        return None
    c, n = Counter(hist.values()).most_common(1)[0]
    return c, n / len(hist)


def p_weekday(hist: dict, d: date):
    cnt = Counter(c for x, c in hist.items() if x.weekday() == d.weekday())
    if not cnt:
        return None
    c, n = cnt.most_common(1)[0]
    return c, n / sum(cnt.values())


def p_monthday(hist: dict, d: date):
    cnt = Counter(c for x, c in hist.items() if x.day == d.day)
    if sum(cnt.values()) < 2:
        return None
    c, n = cnt.most_common(1)[0]
    return c, n / sum(cnt.values())


def best_period(hist: dict) -> tuple[int, float] | None:
    """Perioda p (dny), při které platí 'dnes = stejná akce jako před p dny' nejčastěji.
    Z téměř stejně dobrých period se bere nejkratší (40 dní je jen násobek skutečných 5)."""
    scored = []
    for p in range(2, MAX_PERIOD + 1):
        pairs = [(c, hist[x - timedelta(days=p)]) for x, c in hist.items() if x - timedelta(days=p) in hist]
        if len(pairs) >= 8:
            scored.append((p, sum(a == b for a, b in pairs) / len(pairs)))
    if not scored:
        return None
    top = max(acc for _, acc in scored)
    return next((p, acc) for p, acc in scored if acc >= top - 0.03)


def p_cycle(hist: dict, d: date):
    bp = best_period(hist)
    if not bp:
        return None
    p, acc = bp
    c = hist.get(d - timedelta(days=p))
    return (c, acc) if c else None


PREDICTORS = {
    "nejčastější akce (základ)": p_baseline,
    "stejný den v týdnu": p_weekday,
    "stejný den v měsíci": p_monthday,
    "cyklus (shoda s N dny zpět)": p_cycle,
}


# ---------------------------------------------------------------- vyhodnocení
def backtest(days: dict[date, str], last: int = 90) -> dict[str, tuple[int, int]]:
    ds = sorted(days)
    targets = ds[MIN_HISTORY:][-last:]
    res = {name: [0, 0] for name in PREDICTORS}
    for d in targets:
        hist = {x: days[x] for x in ds if x < d}
        for name, fn in PREDICTORS.items():
            pred = fn(hist, d)
            if pred is None:
                continue
            res[name][1] += 1
            res[name][0] += pred[0] == days[d]
    return {k: (v[0], v[1]) for k, v in res.items()}


def evaluate(days: dict[date, str]) -> dict:
    n = len(days)
    out = {"n_days": n, "scores": {}, "verdict": "", "best": None, "pattern": False}
    if n < MIN_DAYS:
        out["verdict"] = (f"Zatím jen {n} dní dat. Na posouzení vzorců je potřeba aspoň {MIN_DAYS} dní "
                          f"(ideálně 3 měsíce).")
        return out
    bt = backtest(days)
    out["scores"] = bt
    acc = {k: (h / t if t else 0.0) for k, (h, t) in bt.items()}
    base = acc["nejčastější akce (základ)"]
    cand = {k: v for k, v in acc.items() if not k.startswith("nejčastější")}
    best = max(cand, key=cand.get)
    out["best"] = best
    if cand[best] >= base + 0.15 and cand[best] >= 0.5:
        out["pattern"] = True
        out["verdict"] = (f"Vzorec nalezen: '{best}' trefil {cand[best]:.0%} dní, "
                          f"zatímco tip nejčastější akce jen {base:.0%}.")
    else:
        out["verdict"] = (f"Spolehlivý vzorec zatím nenalezen (nejlepší '{best}': {cand[best]:.0%}, "
                          f"základ: {base:.0%}). Akce mohou být náhodné, řízené skladem/sezónou, "
                          f"nebo je dat pořád málo.")
    return out


def forecast(days: dict[date, str], method: str, horizon: int = 14) -> list[tuple[date, str, float]]:
    fn = PREDICTORS[method]
    hist = dict(days)
    d0 = max(days)
    res = []
    for i in range(1, horizon + 1):
        d = d0 + timedelta(days=i)
        pred = fn(hist, d)
        if pred is None:
            break
        hist[d] = pred[0]  # další den se může opřít o předchozí odhad
        res.append((d, pred[0], pred[1]))
    return res


# ---------------------------------------------------------------- report
def report(db: Path, horizon: int) -> None:
    full = load_days(db)
    if not full:
        print("Databáze je prázdná. Nejdřív spusťte: python tracker.py")
        return
    days = {d: v["label"] for d, v in full.items()}
    ds = sorted(days)
    print(f"=== Historie: {ds[0]} až {ds[-1]} ({len(ds)} dní se záznamem) ===\n")
    print("--- Posledních 14 dní: denní akce ---")
    for d in ds[-14:]:
        v = full[d]
        print(f"{d} {WEEKDAYS[d.weekday()]}  {v['daily'][:80] or NO_DAILY}" + (f"   [kód {v['code']}]" if v["code"] else ""))

    missing = sum(1 for v in days.values() if v == NO_DAILY)
    if missing:
        print(f"\nPozn.: v {missing} dnech nebyla rozpoznána denní akce (v liště nebylo 'dnes'?). "
              f"Pokud to není pravda, pošlete text lišty a upravíme rozpoznávání.")

    w = min(max(len(c) for c in days.values()) + 2, 40)
    print("\n--- Typy denních akcí (celkem) ---")
    for c, n in Counter(days.values()).most_common():
        print(f"  {c:<{w}}{n:>4}×  ({n / len(days):.0%})")

    print("\n--- Které akce se opakují a kdy se mohou vrátit ---")
    occ = defaultdict(list)
    for d in ds:
        occ[days[d]].append(d)
    rows = []
    for c, lst in occ.items():
        if c == NO_DAILY or len(lst) < 2:
            continue
        gaps = [(b - a).days for a, b in zip(lst, lst[1:])]
        med = statistics.median(gaps)
        nxt = lst[-1] + timedelta(days=round(med)) if len(lst) >= 3 else None
        rows.append((nxt or date.max, c, len(lst), lst[-1], med, min(gaps), max(gaps), nxt))
    if rows:
        print(f"  {'akce':<{w}}{'počet':>6}  {'naposledy':<11}{'odstup (medián/min/max)':<26}další výskyt (odhad)")
        for _, c, n, last, med, lo, hi, nxt in sorted(rows):
            print(f"  {c:<{w}}{n:>6}  {last!s:<11}{med:>5.1f} / {lo} / {hi:<14}{nxt if nxt else 'málo dat (potřeba 3 výskyty)'}")
        print("  (odhad = poslední výskyt + typický odstup; je orientační, akce nemusí být pravidelné)")
    else:
        print("  Zatím se žádná akce neopakovala.")
    once = [c for c, lst in occ.items() if len(lst) == 1 and c != NO_DAILY]
    if once:
        print("  Zatím jednorázové: " + "; ".join(once))

    print("\n--- Typ akce podle dne v týdnu ---")
    table = defaultdict(lambda: [0] * 7)
    for d, c in days.items():
        table[c][d.weekday()] += 1
    print("  " + " " * w + "".join(f"{x:>4}" for x in WEEKDAYS))
    for c in sorted(table):
        print(f"  {c:<{w}}" + "".join(f"{v:>4}" for v in table[c]))

    codes = defaultdict(list)
    for d in ds:
        if full[d]["code"]:
            codes[full[d]["code"]].append(d)
    if codes:
        print("\n--- Slevové kódy ---")
        for code, lst in sorted(codes.items(), key=lambda x: -len(x[1])):
            print(f"  {code:<20}{len(lst)}×   poprvé {lst[0]}, naposledy {lst[-1]}")

    con = sqlite3.connect(db)
    lt = con.execute("SELECT long_term_text, MIN(local_date), MAX(local_date) FROM snapshots "
                     "WHERE long_term_text != '' GROUP BY long_term_text ORDER BY MIN(local_date)").fetchall()
    if lt:
        print("\n--- Dlouhodobé / sezónní akce (zvlášť od denních) ---")
        for text, first, last in lt:
            print(f"  {first} až {last}: {text[:100]}")

    ev = evaluate(days)
    print("\n--- Existuje vzorec ve střídání? ---")
    print(ev["verdict"])
    for name, (h, t) in ev["scores"].items():
        print(f"  {name:<32}{h}/{t}  = {h / t:.0%}" if t else f"  {name:<32}nedostatek dat")
    if ev["best"]:
        bp = best_period(days)
        if bp and ev["best"].startswith("cyklus"):
            print(f"  nejlepší perioda: {bp[0]} dní (shoda {bp[1]:.0%})")
        method = ev["best"] if ev["pattern"] else "stejný den v týdnu"
        label = "Předpověď" if ev["pattern"] else "Orientační tip (vzorec nepotvrzen, brát s rezervou)"
        print(f"\n--- {label}: metoda '{method}' ---")
        for d, c, conf in forecast(days, method, horizon):
            print(f"  {d} {WEEKDAYS[d.weekday()]}  {c:<{w}} jistota {conf:.0%}")


def export_csv(db: Path, path: Path) -> None:
    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT local_date, fetched_at, offer_key, daily_text, code, discount_pct, discount_czk, "
        "min_purchase_czk, free_shipping, long_term_text, link FROM snapshots ORDER BY fetched_at"
    ).fetchall()
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # BOM kvůli Excelu
        wr = csv.writer(f)
        wr.writerow(["datum", "zachyceno", "typ_akce", "denni_akce", "kod", "sleva_pct", "sleva_kc",
                     "min_nakup_kc", "doprava_zdarma", "dlouhodoba_akce", "odkaz"])
        wr.writerows(rows)
    print(f"Exportováno {len(rows)} řádků do {path}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--csv", type=Path)
    ap.add_argument("--days", type=int, default=14, help="délka předpovědi")
    a = ap.parse_args()
    if a.csv:
        export_csv(a.db, a.csv)
    else:
        report(a.db, a.days)


if __name__ == "__main__":
    main()
