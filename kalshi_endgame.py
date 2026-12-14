"""
Kalshi-Endspurt: Datensammlung + Kaufsimulation (Paper Trading, es werden KEINE Orders abgeschickt).

Laeuft stuendlich (Workflow kalshi_endgame.yml). Gleiche Logik wie Polymarket (endgame.py + endgame_sim.py):

1. Scanner: offene Kalshi-Maerkte, die in 2-7 Tagen schliessen, Ja-Mid 15-85 %, Mindestvolumen.
   Ausgeschlossen: Sportspiele, Krypto, Wetter, Finanz-/Indexkurse, Tweet-/Post-Zaehler,
   Kombi-Maerkte (Multivariate/Parlays).
   - neue Maerkte -> data/kalshi/markets.csv (erster_preis = Ja-Mid beim ersten Check)
   - einmal pro Tag Preis aller beobachteten Maerkte -> data/kalshi/prices.csv
   - Ergebnisse nach Abrechnung -> data/kalshi/results.csv
   - volles Orderbuch aller offenen Maerkte 2x taeglich (06 und 16 UTC) -> data/kalshi/books_JJJJ-MM-TT.csv
2. Simulation: Universum = neu erfasste Maerkte, deren Favorit beim ersten Check bei 65-75 % liegt.
   Stuendliche Pruefung bis Marktende -> data/kalshi/sim_checks_JJJJ-MM-TT.csv
   Kauf (je Spread-Schwelle 1/2/3/5 ¢, Hauptregel 3 ¢) beim ersten Check mit:
     Mid des Favoriten 65-75 %, Spread <= Schwelle, 100 $ bis best Ask + 3 ¢ fuellbar, Markt offen,
     Variante 24h  = innerhalb 24 h nach Erstfund und >= 1 Tag Restlaufzeit
     Variante 2-5d = 2-5 Tage Restlaufzeit
   -> data/kalshi/sim_trades.csv, Auswertung -> data/kalshi/sim_summary.csv
   Kaufpreis = Durchschnittspreis fuer 100 $ aus dem Orderbuch + Kalshi-Taker-Gebuehr
   round_up(M x 0.07 x C x P x (1-P)) je Order (M = Multiplikator der Serie).

Preise in Cent (0-100), Mengen im Orderbuch in $ (Preis x Kontrakte).
"""
import csv
import json
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

import orderbook

API = os.environ.get("KALSHI_API") or "https://api.elections.kalshi.com/trade-api/v2"
DIR = os.path.join("data", "kalshi")
MARKETS_FILE = os.path.join(DIR, "markets.csv")
PRICES_FILE = os.path.join(DIR, "prices.csv")
RESULTS_FILE = os.path.join(DIR, "results.csv")
STATE_FILE = os.path.join(DIR, "state.json")
TRADES_FILE = os.path.join(DIR, "sim_trades.csv")
SUMMARY_FILE = os.path.join(DIR, "sim_summary.csv")


def env(name, default):
    return orderbook.env_float(name, default)


MIN_DAYS = env("KALSHI_MIN_DAYS", 2)
MAX_DAYS = env("KALSHI_MAX_DAYS", 7)
MIN_VOLUME = env("KALSHI_MIN_VOLUME", 500)        # gehandelte Kontrakte gesamt
P_LOW, P_HIGH = env("KALSHI_P_LOW", 15), env("KALSHI_P_HIGH", 85)
BOOK_HOURS = {6, 16}                              # UTC-Stunden mit vollem Orderbuch aller Maerkte

SIM_START = os.environ.get("KALSHI_SIM_START") or "2026-12-14 00:00"
BAND_LOW, BAND_HIGH = env("SIM_BAND_LOW", 65), env("SIM_BAND_HIGH", 75)
WINDOW_H = env("SIM_WINDOW_H", 24)
MIN_DAYS_LEFT = env("SIM_MIN_DAYS_LEFT", 1)
STAKE = env("SIM_STAKE", 100)
FILL_WINDOW = env("SIM_FILL_WINDOW", 3)
THRESHOLDS = [1, 2, 3, 5]
MAIN = 3
VARIANTS = ["24h", "2-5d"]
TAKER_RATE = 0.07

EXCLUDE_CATEGORIES = {"sports", "crypto", "climate and weather", "weather", "financials"}
GAME_RE = re.compile(r"\bvs\.?\b|\bv\.\s|\bgame\b|\bmatch\b|\bmap \d|\bspread\b|\btotal (points|goals|runs)\b|"
                     r"\bover/under\b|\bwins? by\b|\bmoneyline\b|\bat [A-Z][a-z]+ [A-Z]", re.I)
TOPIC_RE = re.compile(r"#\s*(tweets|posts)|\btweets?\b.*\b(between|how many)|\bposts? on (x|truth)|"
                      r"truth social posts|\bmentions? on x\b", re.I)
SPORT_HINT = re.compile(r"\b(nfl|nba|nhl|mlb|ncaa|wnba|mls|ufc|atp|wta|premier league|la liga|serie a|bundesliga|"
                        r"champions league|f1|formula 1|pga|nascar|esports|lol|cs2|valorant)\b", re.I)

MARKET_FIELDS = ["erfasst_am", "ticker", "event_ticker", "series_ticker", "event", "frage", "antwort",
                 "kategorie", "schliesst", "volumen", "erster_preis", "fee_type", "fee_multiplier"]
PRICE_FIELDS = ["datum", "ticker", "tage_bis_ende", "ja_prozent", "status", "ja_bid", "ja_ask",
                "spread_ct", "volumen", "volumen_24h", "open_interest"]
RESULT_FIELDS = ["ticker", "ergebnis", "erkannt_am"]
BOOK_FIELDS = ["zeit", "ticker", "seite", "tage_bis_ende", "ja_prozent", *orderbook.PROFILE_FIELDS]
CHECK_FIELDS = (["zeit", "ticker", "event_ticker", "stunde", "tage_bis_ende", "seite", "status", "mid_fav"]
                + orderbook.PROFILE_FIELDS
                + ["fill_100", "kontrakte_100", "fee_mult", "fee_ct", "einstand_ct", "im_band",
                   "fenster_24h", "fenster_2_5d"]
                + [f"kauf_{t}ct" for t in THRESHOLDS])
TRADE_FIELDS = ["zeit", "ticker", "event_ticker", "event", "frage", "antwort", "schliesst", "kategorie",
                "seite", "variante", "schwelle_ct", "hauptregel", "stunde", "tage_bis_ende", "mid_fav",
                "best_bid", "best_ask", "spread_ct", "fill_100", "fee_mult", "fee_ct", "einstand_ct",
                "anteile", "einsatz_usd"]
SUMMARY_FIELDS = ["stand", "variante", "auswahl", "schwelle_ct", "trades", "aufgeloest", "offen",
                  "treffer_pct", "avg_mid", "avg_einstand", "rendite_pct", "gewinn_usd",
                  "maerkte_beendet", "nie_gekauft"]


# ---------------------------------------------------------------- Hilfen

def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def parse_utc(s):
    s = str(s).replace("Z", "+00:00")
    try:
        t = datetime.fromisoformat(s)
    except ValueError:
        t = datetime.strptime(s[:16].replace("T", " "), "%Y-%m-%d %H:%M")
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def get_json(path, params=None, tries=4):
    for i in range(tries):
        try:
            r = requests.get(f"{API}{path}", params=params, timeout=30)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 * (i + 1))
                continue
            print("Kalshi:", r.status_code, path, r.text[:200])
            return None
        except (requests.RequestException, ValueError):
            time.sleep(2 * (i + 1))
    return None


def cents(m, key):
    """Preis eines Markt-Felds in Cent; neue API liefert *_dollars als String, alte API Cent-Integer."""
    v = m.get(f"{key}_dollars")
    if v not in (None, ""):
        try:
            return round(float(v) * 100, 2)
        except (TypeError, ValueError):
            pass
    v = m.get(key)
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def num(m, key):
    for k in (key, f"{key}_fp"):
        try:
            if m.get(k) not in (None, ""):
                return float(m.get(k))
        except (TypeError, ValueError):
            pass
    return 0.0


def yes_quote(m):
    """(bid, ask, mid) des Ja-Kontrakts in Cent. Ohne Bid/Ask: letzter Preis."""
    bid, ask = cents(m, "yes_bid"), cents(m, "yes_ask")
    if bid and ask and 0 < bid < ask < 100:
        return bid, ask, round((bid + ask) / 2, 2)
    last = cents(m, "last_price")
    return bid, ask, last if last else None


def days_left(m, now):
    t = m.get("close_time") or m.get("expected_expiration_time") or m.get("expiration_time")
    try:
        return (parse_utc(t) - now).total_seconds() / 86400
    except (TypeError, ValueError):
        return None


def is_open(m):
    return str(m.get("status") or "").lower() in ("open", "active")


# ---------------------------------------------------------------- Abruf

def fetch_events(now):
    """Offene Events mit Maerkten. Rueckgabe: Liste (event, market)."""
    out, cursor = [], None
    max_ts = int((now + timedelta(days=MAX_DAYS)).timestamp())
    for _ in range(200):
        p = {"status": "open", "with_nested_markets": "true", "limit": 200}
        if cursor:
            p["cursor"] = cursor
        data = get_json("/events", p)
        if not data:
            break
        for ev in data.get("events") or []:
            for m in ev.get("markets") or []:
                try:
                    if parse_utc(m.get("close_time")).timestamp() > max_ts:
                        continue
                except (TypeError, ValueError):
                    continue
                out.append((ev, m))
        cursor = data.get("cursor")
        if not cursor:
            break
    return out


def fetch_markets(tickers):
    """Aktueller Stand einzelner Maerkte: {ticker: market}."""
    tickers = sorted(set(tickers))
    found = {}
    for k in range(0, len(tickers), 50):
        data = get_json("/markets", {"tickers": ",".join(tickers[k:k + 50]), "limit": 100})
        for m in (data or {}).get("markets") or []:
            found[m.get("ticker")] = m
    for t in tickers:  # Fallback einzeln
        if t not in found:
            d = get_json(f"/markets/{t}")
            if d and d.get("market"):
                found[t] = d["market"]
    return found


SERIES_CACHE = {}


def series_fee(series_ticker):
    """(fee_type, fee_multiplier) einer Serie; Standard: quadratic, 1."""
    if not series_ticker:
        return "", 1.0
    if series_ticker not in SERIES_CACHE:
        d = get_json(f"/series/{series_ticker}") or {}
        s = d.get("series") or {}
        try:
            mult = float(s.get("fee_multiplier") if s.get("fee_multiplier") not in (None, "") else 1)
        except (TypeError, ValueError):
            mult = 1.0
        SERIES_CACHE[series_ticker] = (str(s.get("fee_type") or ""), mult)
    return SERIES_CACHE[series_ticker]


def _levels(ob, side):
    """Bids einer Seite als [(preis 0-1, kontrakte)]; neue API *_dollars, alte API Cent."""
    raw = ob.get(f"{side}_dollars")
    if raw:
        return [(float(p), float(q)) for p, q in raw if float(q) > 0]
    raw = ob.get(side) or []
    return [(float(p) / 100, float(q)) for p, q in raw if float(q) > 0]


def get_books(ticker):
    """((ja_bids, ja_asks), (nein_bids, nein_asks)) - Kalshi liefert nur Bids; Ask Ja = 1 - Bid Nein."""
    d = get_json(f"/markets/{ticker}/orderbook")
    if not d:
        return None
    ob = d.get("orderbook") or d.get("orderbook_fp") or {}
    yb, nb = _levels(ob, "yes"), _levels(ob, "no")
    yes_bids = sorted(yb, reverse=True)
    no_bids = sorted(nb, reverse=True)
    yes_asks = sorted((round(1 - p, 4), q) for p, q in no_bids)
    no_asks = sorted((round(1 - p, 4), q) for p, q in yes_bids)
    return (yes_bids, yes_asks), (no_bids, no_asks)


# ---------------------------------------------------------------- Filter

def excluded(ev, m):
    cat = str(ev.get("category") or "").lower()
    title = f"{ev.get('title') or ''} {m.get('title') or ''} {m.get('yes_sub_title') or ''}"
    ticker = str(m.get("ticker") or "")
    if ticker.startswith("KXMVE") or m.get("mve_collection_ticker"):
        return True                                  # Kombi-Maerkte / Parlays
    if cat in EXCLUDE_CATEGORIES - {"sports"}:
        return True
    if (cat == "sports" or SPORT_HINT.search(title)) and GAME_RE.search(title):
        return True                                  # Sportspiele; Saison-/Turnier-Futures bleiben
    return bool(TOPIC_RE.search(title))


def candidates(now):
    """Maerkte im Fenster. Gibt im Log aus, wie viele an welchem Filter haengen bleiben (inkl. Volumen)."""
    out = []
    stats = {}

    def count(stage, ev, m):
        c = str(ev.get("category") or "?")
        k = stats.setdefault(stage, {}).setdefault(c, [0, 0.0])
        k[0] += 1
        k[1] += num(m, "volume")

    for ev, m in fetch_events(now):
        count("0 bis 7 Tage, alle", ev, m)
        if not is_open(m):
            continue
        d = days_left(m, now)
        if d is None or not (MIN_DAYS <= d <= MAX_DAYS):
            continue
        count("1 schliesst in 2-7 Tagen", ev, m)
        if excluded(ev, m):
            continue
        count("2 nach Ausschluss (Sport-Spiele, Krypto, Wetter, Finanzen, Kombis)", ev, m)
        _, _, mid = yes_quote(m)
        if mid is None or not (P_LOW <= mid <= P_HIGH):
            continue
        count("3 Ja-Preis 15-85 %", ev, m)
        if num(m, "volume") < MIN_VOLUME:
            continue
        count("4 Volumen >= Minimum", ev, m)
        out.append((ev, m))
    for stage in sorted(stats):
        cats = stats[stage]
        n = sum(v[0] for v in cats.values())
        vol = sum(v[1] for v in cats.values())
        top = sorted(cats.items(), key=lambda kv: -kv[1][1])[:8]
        print(f"[Filter] {stage}: {n} Maerkte, {vol:,.0f} Kontrakte Volumen | "
              + "; ".join(f"{c}: {v[0]} / {v[1]:,.0f}" for c, v in top))
    return out


# ---------------------------------------------------------------- Gebuehr

def fee_cents_per_contract(mult, price_ct, contracts):
    """Kalshi-Taker-Gebuehr je Kontrakt in Cent (Order-Gebuehr auf ganze Cent aufgerundet)."""
    if contracts <= 0:
        return 0.0
    q = price_ct / 100
    fee_usd = math.ceil(100 * mult * TAKER_RATE * contracts * q * (1 - q) - 1e-9) / 100
    return round(100 * fee_usd / contracts, 3)


# ---------------------------------------------------------------- Simulation

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"sim": {}}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=0, sort_keys=True)


def sim_register(state, new_rows, now):
    start = parse_utc(SIM_START)
    added = 0
    for x in new_rows:
        p = float(x["erster_preis"])
        fav = max(p, 100 - p)
        if parse_utc(x["erfasst_am"]) < start or not (BAND_LOW <= fav <= BAND_HIGH):
            continue
        state["sim"][x["ticker"]] = {
            "start": x["erfasst_am"], "seite": "ja" if p >= 50 else "nein", "fav0": fav,
            "event_ticker": x["event_ticker"], "event": x["event"], "frage": x["frage"],
            "antwort": x["antwort"], "schliesst": x["schliesst"], "kategorie": x["kategorie"],
            "fee_mult": x["fee_multiplier"] or 1, "gekauft": {}, "fertig": False}
        added += 1
    return added


def sim_check(ticker, s, m, books, now):
    stamp = now.strftime("%Y-%m-%d %H:%M")
    hours = round((now - parse_utc(s["start"])).total_seconds() / 3600, 2)
    side = s["seite"]
    row = {k: "" for k in CHECK_FIELDS}
    row.update({"zeit": stamp, "ticker": ticker, "event_ticker": s["event_ticker"], "stunde": hours,
                "seite": side})
    if not m:
        row["status"] = "nicht_gefunden"
        return row, []
    d = days_left(m, now)
    win = {"24h": d is not None and hours <= WINDOW_H and d >= MIN_DAYS_LEFT,
           "2-5d": d is not None and 2 <= d <= 5}
    row.update({"tage_bis_ende": "" if d is None else round(d, 2), "status": m.get("status", ""),
                "fenster_24h": int(win["24h"]), "fenster_2_5d": int(win["2-5d"])})
    if not is_open(m) or books is None:
        return row, []
    bids, asks = books[0] if side == "ja" else books[1]
    row.update(orderbook.side_profile(bids, asks))
    if not bids or not asks:
        return row, []
    best_bid, best_ask = bids[0][0] * 100, asks[0][0] * 100
    mid_fav = round((best_bid + best_ask) / 2, 2)
    spread = round(best_ask - best_bid, 2)
    fill = orderbook.walk(asks, usd=STAKE, window=FILL_WINDOW)
    fill_avg = fill["avg"] if fill and fill["voll"] else None
    contracts = fill["anteile"] if fill else 0
    mult = float(s.get("fee_mult") or 1)
    fee = fee_cents_per_contract(mult, fill_avg or best_ask, contracts or STAKE / (best_ask / 100))
    in_band = BAND_LOW <= mid_fav <= BAND_HIGH
    row.update({"mid_fav": mid_fav, "fill_100": "" if fill_avg is None else fill_avg,
                "kontrakte_100": contracts, "fee_mult": mult, "fee_ct": fee,
                "einstand_ct": "" if fill_avg is None else round(fill_avg + fee, 3), "im_band": int(in_band)})
    trades = []
    for t in THRESHOLDS:
        ok = in_band and fill_avg is not None and spread <= t + 1e-9
        row[f"kauf_{t}ct"] = int(ok)
        if not ok:
            continue
        for v in VARIANTS:
            key = f"{v}:{t}"
            if not win[v] or key in s["gekauft"]:
                continue
            cost = fill_avg + fee
            s["gekauft"][key] = stamp
            trades.append({
                "zeit": stamp, "ticker": ticker, "event_ticker": s["event_ticker"], "event": s["event"],
                "frage": s["frage"], "antwort": s["antwort"], "schliesst": s["schliesst"],
                "kategorie": s["kategorie"], "seite": side, "variante": v, "schwelle_ct": t,
                "hauptregel": int(t == MAIN), "stunde": hours, "tage_bis_ende": round(d, 2),
                "mid_fav": mid_fav, "best_bid": round(best_bid, 2), "best_ask": round(best_ask, 2),
                "spread_ct": spread, "fill_100": fill_avg, "fee_mult": mult, "fee_ct": fee,
                "einstand_ct": round(cost, 3), "anteile": round(STAKE / (cost / 100), 4),
                "einsatz_usd": STAKE})
    return row, trades


def summarize(state, now):
    trades = read_csv(TRADES_FILE)
    results = {x["ticker"]: x["ergebnis"] for x in read_csv(RESULTS_FILE)}
    ended = [t for t, s in state["sim"].items() if s["fertig"]]
    out = []
    for v in VARIANTS:
        for pick in ("alle", "ein_markt_pro_event"):
            for t in THRESHOLDS:
                tt = [x for x in trades if x["variante"] == v and x["schwelle_ct"] == str(t)]
                bought = {x["ticker"] for x in tt}
                if pick == "ein_markt_pro_event":
                    best = {}
                    for x in tt:
                        k = x["event_ticker"] or x["ticker"]
                        if k not in best or float(x["mid_fav"]) > float(best[k]["mid_fav"]):
                            best[k] = x
                    tt = list(best.values())
                done = wins = 0
                pnl = stake = 0.0
                for x in tt:
                    r = results.get(x["ticker"])
                    if r not in ("0", "1"):
                        continue
                    won = (r == "1") == (x["seite"] == "ja")
                    done += 1
                    wins += won
                    stake += float(x["einsatz_usd"])
                    pnl += float(x["anteile"]) * (1.0 if won else 0.0) - float(x["einsatz_usd"])
                out.append({
                    "stand": now.strftime("%Y-%m-%d %H:%M"), "variante": v, "auswahl": pick,
                    "schwelle_ct": t, "trades": len(tt), "aufgeloest": done, "offen": len(tt) - done,
                    "treffer_pct": round(100 * wins / done, 1) if done else "",
                    "avg_mid": round(sum(float(x["mid_fav"]) for x in tt) / len(tt), 2) if tt else "",
                    "avg_einstand": round(sum(float(x["einstand_ct"]) for x in tt) / len(tt), 2) if tt else "",
                    "rendite_pct": round(100 * pnl / stake, 1) if stake else "",
                    "gewinn_usd": round(pnl, 2), "maerkte_beendet": len(ended),
                    "nie_gekauft": len([x for x in ended if x not in bought])})
    with open(SUMMARY_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
        w.writeheader()
        w.writerows(out)
    return out


# ---------------------------------------------------------------- Hauptlauf

def result_of(m):
    """1 = Ja, 0 = Nein, None = noch nicht abgerechnet."""
    r = str(m.get("result") or "").lower()
    if str(m.get("status") or "").lower() in ("settled", "finalized", "determined") or r in ("yes", "no"):
        return {"yes": 1, "no": 0}.get(r)
    return None


def main():
    os.makedirs(DIR, exist_ok=True)
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%d %H:%M")
    today = now.strftime("%Y-%m-%d")
    state = load_state()

    # 1) Neue Maerkte im Fenster
    cands = candidates(now)
    print(f"{len(cands)} Kandidaten im Fenster")
    if cands:
        print("Beispiel-Markt-Felder:", sorted(cands[0][1].keys()))
    known = {x["ticker"] for x in read_csv(MARKETS_FILE)}
    new = []
    for ev, m in cands:
        t = m.get("ticker")
        if t in known:
            continue
        ftype, mult = series_fee(ev.get("series_ticker") or m.get("series_ticker"))
        new.append({"erfasst_am": stamp, "ticker": t, "event_ticker": m.get("event_ticker") or ev.get("event_ticker"),
                    "series_ticker": ev.get("series_ticker", ""), "event": ev.get("title", ""),
                    "frage": m.get("title", ""), "antwort": m.get("yes_sub_title") or m.get("subtitle") or "Ja",
                    "kategorie": ev.get("category", ""), "schliesst": str(m.get("close_time") or "")[:16],
                    "volumen": round(num(m, "volume")), "erster_preis": yes_quote(m)[2],
                    "fee_type": ftype, "fee_multiplier": mult})
    if new:
        orderbook.csv_append(MARKETS_FILE, MARKET_FIELDS, new)
    added = sim_register(state, new, now)

    # 2) Stand aller beobachteten, noch nicht abgerechneten Maerkte
    tracked = read_csv(MARKETS_FILE)
    resolved = {x["ticker"] for x in read_csv(RESULTS_FILE)}
    open_t = [x["ticker"] for x in tracked if x["ticker"] not in resolved
              and parse_utc(x["schliesst"]) > now - timedelta(days=30)]
    markets = fetch_markets(open_t) if open_t else {}

    priced = {(x["datum"], x["ticker"]) for x in read_csv(PRICES_FILE)}
    prices, results = [], []
    for t in open_t:
        m = markets.get(t)
        if not m:
            continue
        r = result_of(m)
        if r is not None:
            results.append({"ticker": t, "ergebnis": r, "erkannt_am": stamp})
            continue
        if (today, t) in priced or not is_open(m):
            continue
        bid, ask, mid = yes_quote(m)
        d = days_left(m, now)
        prices.append({"datum": today, "ticker": t, "tage_bis_ende": "" if d is None else round(d, 2),
                       "ja_prozent": "" if mid is None else mid, "status": m.get("status", ""),
                       "ja_bid": "" if bid is None else bid, "ja_ask": "" if ask is None else ask,
                       "spread_ct": round(ask - bid, 2) if bid and ask else "",
                       "volumen": round(num(m, "volume")), "volumen_24h": round(num(m, "volume_24h")),
                       "open_interest": round(num(m, "open_interest"))})
    if prices:
        orderbook.csv_append(PRICES_FILE, PRICE_FIELDS, prices)
    if results:
        orderbook.csv_append(RESULTS_FILE, RESULT_FIELDS, results)

    # 3) Orderbuecher: Simulation stuendlich, alle offenen Maerkte 2x taeglich
    sim_active = []
    for t, s in state["sim"].items():
        if s["fertig"]:
            continue
        m = markets.get(t)
        if (m and (result_of(m) is not None or not is_open(m))) or (not m and parse_utc(s["schliesst"]) < now):
            s["fertig"] = True
        else:
            sim_active.append(t)
    full = now.hour in BOOK_HOURS
    book_t = sorted(set(sim_active) | ({t for t in open_t if markets.get(t) and is_open(markets[t])} if full else set()))
    with ThreadPoolExecutor(max_workers=4) as pool:
        books = dict(zip(book_t, pool.map(get_books, book_t)))

    if full:
        rows = []
        for t in book_t:
            m, b = markets.get(t), books.get(t)
            if not m or not b:
                continue
            d = days_left(m, now)
            for side, (bids, asks) in (("ja", b[0]), ("nein", b[1])):
                rows.append({"zeit": stamp, "ticker": t, "seite": side,
                             "tage_bis_ende": "" if d is None else round(d, 2),
                             "ja_prozent": yes_quote(m)[2] or "", **orderbook.side_profile(bids, asks)})
        if rows:
            orderbook.csv_append(os.path.join(DIR, f"books_{now:%Y-%m-%d}.csv"), BOOK_FIELDS, rows)

    checks, trades = [], []
    for t in sim_active:
        row, tr = sim_check(t, state["sim"][t], markets.get(t), books.get(t), now)
        checks.append(row)
        trades.extend(tr)
    if checks:
        orderbook.csv_append(os.path.join(DIR, f"sim_checks_{now:%Y-%m-%d}.csv"), CHECK_FIELDS, checks)
    if trades:
        orderbook.csv_append(TRADES_FILE, TRADE_FIELDS, trades)
    save_state(state)
    summary = summarize(state, now)

    print(f"{len(new)} neue Maerkte ({added} im Sim-Universum), {len(prices)} Tagespreise, "
          f"{len(results)} Ergebnisse, {len(checks)} Sim-Pruefungen, {len(trades)} simulierte Kaeufe")
    for x in summary:
        if x["schwelle_ct"] == MAIN:
            print(x)


if __name__ == "__main__":
    main()
