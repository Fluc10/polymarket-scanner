"""
Orderbuch-Auswertung fuer Polymarket (CLOB).

Fuer einen Markt werden die Orderbuecher von Ja- und Nein-Token geholt und
berechnet, zu welchem Durchschnittspreis ein Kauf von TRADE_SIZE $ tatsaechlich
gefuellt wuerde - nur ueber die Preisstufen innerhalb von FILL_WINDOW Cent ueber
dem besten Ask.

Handelbar = Spread <= MAX_SPREAD Cent UND TRADE_SIZE $ innerhalb des Fensters fuellbar.
Alle Preise in Cent (0-100).
"""
import csv
import json
import os
import time

import requests

CLOB = "https://clob.polymarket.com"
DATA = "https://data-api.polymarket.com"


def env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


TRADE_SIZE = env_float("TRADE_SIZE", 100)    # Einsatz pro Trade in $
FILL_WINDOW = env_float("FILL_WINDOW", 5)    # Cent ueber dem besten Ask, die durchlaufen werden
MAX_SPREAD = env_float("MAX_SPREAD", 5)      # maximaler Spread in Cent fuer "handelbar"


def get_book(token_id, tries=3):
    """Orderbuch eines Tokens: (bids absteigend, asks aufsteigend) als Listen (preis, menge)."""
    if not token_id:
        return None
    for i in range(tries):
        try:
            r = requests.get(f"{CLOB}/book", params={"token_id": token_id}, timeout=20)
            if r.status_code == 200:
                d = r.json()
                bids = sorted(((float(x["price"]), float(x["size"])) for x in d.get("bids") or []),
                              reverse=True)
                asks = sorted((float(x["price"]), float(x["size"])) for x in d.get("asks") or [])
                return bids, asks
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 * (i + 1))
                continue
            return None
        except (requests.RequestException, ValueError, KeyError):
            time.sleep(2 * (i + 1))
    return None


def price_history(m, start, stunden):
    """Stuendlicher Ja-Preis eines Gamma-Markts ab `start` (datetime): Liste (unix-zeit, preis 0-1)."""
    try:
        token = json.loads(m.get("clobTokenIds") or "[]")[0]
    except (ValueError, TypeError, IndexError):
        return []
    a = int(start.timestamp())
    for i in range(3):
        try:
            r = requests.get(f"{DATA}/v2/prices-history", timeout=20,
                             params={"token_id": token, "start": a, "end": a + int(stunden * 3600),
                                     "bucket_seconds": 3600})
            if r.status_code == 200:          # 48 Stundenwerte passen immer auf eine Seite
                return [(int(x["timestamp"]), float(x["price"])) for x in r.json().get("data") or []]
            if r.status_code not in (429, 500, 502, 503, 504):
                print("prices-history:", r.status_code, r.text[:150])
                return []
        except (requests.RequestException, ValueError, KeyError):
            pass
        time.sleep(2 * (i + 1))
    return []


def trades_since(m, seit, tries=3):
    """Alle echten Trades eines Gamma-Markts nach `seit` (unix), aelteste zuerst: Liste (zeit, ja_preis ¢, anteile).
    Nein-Trades sind in den Ja-Preis umgerechnet (Nein 60 ¢ = Ja 40 ¢). None, wenn die Abfrage scheitert."""
    if not m.get("conditionId"):
        return None
    out, cursor = [], None
    while True:
        params = {"condition": m["conditionId"], "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        data = None
        for i in range(tries):
            try:
                r = requests.get(f"{DATA}/v2/trades", params=params, timeout=20)
                if r.status_code == 200:
                    data = r.json()
                    break
                if r.status_code not in (429, 500, 502, 503, 504):
                    print("trades:", r.status_code, r.text[:150])
                    return None
            except (requests.RequestException, ValueError):
                pass
            time.sleep(2 * (i + 1))
        if data is None:
            return None
        page = data.get("data") or []
        for x in page:
            if x["outcome_index"] in (0, 1) and x["timestamp"] > seit:
                p = float(x["price"]) * 100
                out.append((int(x["timestamp"]), round(p if x["outcome_index"] == 0 else 100 - p, 2),
                            float(x["size"])))
        cursor = (data.get("pagination") or {}).get("next_cursor")
        if not cursor or not page or page[-1]["timestamp"] <= seit:     # neueste zuerst
            return sorted(out)


def walk(asks, usd=None, window=None):
    """Kauf ueber die Ask-Stufen innerhalb von `window` Cent ueber dem besten Ask.
    Rueckgabe: dict(avg Cent, gefuellt $, anteile, voll True/False) oder None."""
    usd = TRADE_SIZE if usd is None else usd
    window = FILL_WINDOW if window is None else window
    if not asks:
        return None
    best = asks[0][0]
    spent = shares = 0.0
    for p, s in asks:
        if p > best + window / 100 + 1e-9 or p <= 0:
            break
        take = min(p * s, usd - spent)
        spent += take
        shares += take / p
        if spent >= usd - 1e-9:
            break
    return {"avg": round(100 * spent / shares, 2) if shares else None,
            "gefuellt": round(spent, 2), "anteile": round(shares, 2),
            "voll": spent >= usd - 0.01}


def books_of(m):
    """Ja- und Nein-Orderbuch eines Gamma-Markts: ((bids, asks), (bids, asks)) oder None."""
    try:
        ids = json.loads(m.get("clobTokenIds") or "[]")
    except (ValueError, TypeError):
        ids = []
    if len(ids) < 2:
        return None
    yes, no = get_book(ids[0]), get_book(ids[1])
    if yes is None:
        return None
    if no is None or (not no[0] and not no[1]):
        # Ersatz: Nein-Buch aus dem Ja-Buch spiegeln (Ja-Bid p == Nein-Ask 1-p)
        no = ([(1 - p, s) for p, s in yes[1]], sorted((1 - p, s) for p, s in yes[0]))
    return yes, no


# ---------------------------------------------------------------- Tiefenprofil (ab 07.12.2026)
# Wie viel $ kann man zu welchem Preis kaufen bzw. wieder verkaufen?
DEPTH_CENTS = [1, 2, 3, 5, 10]              # $ im Ask bis best Ask + X ¢ (bzw. im Bid bis best Bid - X ¢)
FILL_SIZES = [50, 100, 250, 500, 1000]      # Durchschnittspreis fuer einen Kauf dieser Groesse in $
LADDER_CENTS = 20                           # Rohdaten: alle Stufen bis 20 ¢ vom besten Preis ...
LADDER_MAX = 40                             # ... hoechstens 40 Stufen je Seite

PROFILE_FIELDS = (["best_bid", "best_ask", "spread_ct"]
                  + [f"ask_usd_{c}ct" for c in DEPTH_CENTS] + ["ask_usd_gesamt"]
                  + [f"avg_kauf_{u}" for u in FILL_SIZES]
                  + ["bid_usd_1ct", "bid_usd_5ct", "bid_usd_gesamt"]
                  + ["asks", "bids"])


def _usd_within(levels, best, cents, up):
    """$-Volumen (Preis x Menge) aller Stufen bis `cents` vom besten Preis."""
    lim = best + cents / 100 if up else best - cents / 100
    return round(sum(p * s for p, s in levels
                     if (p <= lim + 1e-9 if up else p >= lim - 1e-9)), 2)


def _ladder(levels, best, up):
    """Rohe Stufen als 'preis_ct:usd;...' (usd = Preis x Menge der Stufe)."""
    out = []
    for p, s in levels:
        if len(out) >= LADDER_MAX or abs(p - best) > LADDER_CENTS / 100 + 1e-9:
            break
        out.append(f"{round(p * 100, 2):g}:{round(p * s, 2):g}")
    return ";".join(out)


def side_profile(bids, asks):
    """Tiefenprofil fuer den Kauf eines Tokens (Ja oder Nein). Preise in Cent, Mengen in $."""
    out = {k: "" for k in PROFILE_FIELDS}
    if bids:
        bb = bids[0][0]
        out["best_bid"] = round(bb * 100, 2)
        out["bid_usd_1ct"] = _usd_within(bids, bb, 1, up=False)
        out["bid_usd_5ct"] = _usd_within(bids, bb, 5, up=False)
        out["bid_usd_gesamt"] = round(sum(p * s for p, s in bids), 2)
        out["bids"] = _ladder(bids, bb, up=False)
    if asks:
        ba = asks[0][0]
        out["best_ask"] = round(ba * 100, 2)
        for c in DEPTH_CENTS:
            out[f"ask_usd_{c}ct"] = _usd_within(asks, ba, c, up=True)
        out["ask_usd_gesamt"] = round(sum(p * s for p, s in asks), 2)
        for u in FILL_SIZES:
            f = walk(asks, usd=u, window=100)   # ganzes Buch; leer, wenn es nicht reicht
            out[f"avg_kauf_{u}"] = f["avg"] if f and f["voll"] else ""
        out["asks"] = _ladder(asks, ba, up=True)
    if bids and asks:
        out["spread_ct"] = round((asks[0][0] - bids[0][0]) * 100, 2)
    return out


def book_profile(m):
    """{'ja': profil, 'nein': profil} eines Gamma-Markts oder None."""
    b = books_of(m)
    if b is None:
        return None
    (yb, ya), (nb, na) = b
    return {"ja": side_profile(yb, ya), "nein": side_profile(nb, na)}


def market_book(m):
    """Orderbuch-Kennzahlen eines Gamma-Markts (dict) - Preise in Cent."""
    b = books_of(m)
    if b is None:
        return None
    yes, no = b
    yb, ya = yes
    nb, na = no
    c = lambda v: None if v is None else round(v * 100, 2)
    out = {
        "ja_bid": c(yb[0][0]) if yb else None, "ja_ask": c(ya[0][0]) if ya else None,
        "nein_bid": c(nb[0][0]) if nb else None, "nein_ask": c(na[0][0]) if na else None,
    }
    fy, fn = walk(ya), walk(na)
    out["einstieg_ja"] = fy["avg"] if fy else None
    out["gefuellt_ja"] = fy["gefuellt"] if fy else 0.0
    out["einstieg_nein"] = fn["avg"] if fn else None
    out["gefuellt_nein"] = fn["gefuellt"] if fn else 0.0
    return out


def spread(b, side):
    bid, ask = b.get(f"{side}_bid"), b.get(f"{side}_ask")
    if bid is None or ask is None:
        return None
    return round(ask - bid, 2)


def tradable(b, side):
    """(True/False, Grund) fuer Kauf der Seite 'ja' oder 'nein'."""
    if not b or b.get(f"einstieg_{side}") is None:
        return False, "kein Orderbuch"
    sp = spread(b, side)
    filled = float(b.get(f"gefuellt_{side}") or 0)
    if sp is None:
        return False, "kein Orderbuch"
    if sp > MAX_SPREAD + 1e-9:
        return False, f"Spread zu groß ({sp:.0f} ¢)"
    if filled < TRADE_SIZE - 0.01:
        return False, f"zu wenig Liquidität ({filled:.0f} $ bis +{FILL_WINDOW:.0f} ¢)"
    return True, "handelbar"


def csv_append(path, fields, rows):
    """Haengt Zeilen an eine CSV an. Hat die Datei eine aeltere Spaltenliste,
    wird sie einmalig auf die neue Spaltenliste umgeschrieben (alte Daten bleiben)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            old_fields = reader.fieldnames or []
            old_rows = list(reader) if old_fields != fields else None
        if old_rows is not None:
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                w.writeheader()
                w.writerows(old_rows)
    new_file = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new_file:
            w.writeheader()
        w.writerows(rows)
