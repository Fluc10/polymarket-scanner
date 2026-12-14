"""
Kalshi <-> Polymarket: Gibt es auf der anderen Plattform denselben (oder einen aehnlichen) Markt?

Laeuft alle 6 Stunden (Workflow kalshi_match.yml). Es werden KEINE Orders abgeschickt.

1. Abruf: alle offenen Maerkte beider Plattformen, die in <= XV_MAX_DAYS Tagen enden
   (Polymarket ohne 5/15-Min-Krypto, Kalshi ohne Kombi-Maerkte/Parlays).
2. Band: Markt, dessen Favorit (Ja oder Nein) bei 65-75 % liegt -> auf der anderen Plattform
   wird der aehnlichste Markt gesucht, egal zu welchem Preis. Beide Richtungen:
   Polymarket -> Kalshi und Kalshi -> Polymarket.
   - jeder Band-Markt einmal -> data/kalshi_match/band.csv (mit bestem Treffer oder ohne)
   - jedes gefundene Paar einmal -> data/kalshi_match/pairs.csv (Texte, Regeln, Enddaten)
3. Quoten: bei jedem Lauf Bid/Ask/Mid beider Seiten aller offenen Paare -> quotes.csv
   diff_pp = Polymarket-Ja minus Kalshi-Ja; arb_ct = Bruttogewinn, wenn man Ja auf der einen
   und Nein auf der anderen Seite kauft (ohne Gebuehren; nur sinnvoll bei wirklich gleichem Markt).
4. Ergebnisse: wenn beide abgerechnet sind -> results.csv (gleich aufgeloest ja/nein)
5. Google Sheet: Blaetter "Kalshi-Match" (offene Paare, aktuelle Quoten) und
   "Kalshi-Match Statistik" (Abdeckung je Kategorie, Auflösungs-Vergleich).

Matching (automatisch, ohne LLM): gewichtete Wortueberschneidung (seltene Woerter zaehlen mehr),
Zahlen (Schwellen, Daten) und Enddatum. typ = eng / aehnlich / schwach. Das ist eine Vorauswahl;
ob ein Paar wirklich identisch ist, entscheidet die Regel-Pruefung danach.
"""
import csv
import json
import math
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import gsheet
import kalshi_endgame as kx
import orderbook
from endgame import GAMMA, category as pm_category, get_json as pm_get, tags_of

DIR = os.path.join("data", "kalshi_match")
BAND_FILE = os.path.join(DIR, "band.csv")
PAIRS_FILE = os.path.join(DIR, "pairs.csv")
QUOTES_FILE = os.path.join(DIR, "quotes.csv")
RESULTS_FILE = os.path.join(DIR, "results.csv")
STATS_FILE = os.path.join(DIR, "stats.csv")
STATE_FILE = os.path.join(DIR, "state.json")

env = orderbook.env_float
MAX_DAYS = env("XV_MAX_DAYS", 30)
BAND_LOW, BAND_HIGH = env("XV_BAND_LOW", 65), env("XV_BAND_HIGH", 75)
MIN_SCORE = env("XV_MIN_SCORE", 0.35)       # darunter: kein Treffer
MAX_END_DIFF = env("XV_MAX_END_DIFF", 7)    # Enddaten duerfen hoechstens so weit auseinander liegen
PM_MIN_VOL = env("XV_PM_MIN_VOLUME", 500)   # Band-Markt auf Polymarket: Mindestvolumen in $
K_MIN_VOL = env("XV_K_MIN_VOLUME", 100)     # Band-Markt auf Kalshi: Mindestvolumen in Kontrakten

BAND_FIELDS = ["erfasst_am", "plattform", "id", "event", "frage", "antwort", "kategorie", "ende",
               "fav_prozent", "volumen", "bester_score", "typ", "pair_id"]
PAIR_FIELDS = ["erfasst_am", "pair_id", "quelle", "score", "typ", "zahlen_gleich", "ende_diff_tage",
               "pm_id", "pm_slug", "pm_event", "pm_frage", "pm_antwort", "pm_ende", "pm_kategorie",
               "pm_regel", "k_ticker", "k_series", "k_event", "k_frage", "k_antwort", "k_ende",
               "k_kategorie", "k_regel"]
QUOTE_FIELDS = ["zeit", "pair_id", "tage_bis_ende", "pm_bid", "pm_ask", "pm_mid", "pm_spread",
                "pm_vol24", "k_bid", "k_ask", "k_mid", "k_spread", "k_vol24", "diff_pp",
                "diff_invertiert_pp", "arb_ct"]
RESULT_FIELDS = ["pair_id", "pm_ergebnis", "k_ergebnis", "gleich", "erkannt_am"]
STATS_FIELDS = ["zeit", "plattform", "kategorie", "band_maerkte", "eng", "aehnlich", "schwach", "kein"]

STOP = set("""will the a an be by on in of at to for than or and before after this that is are was
with from as it its yes no who what which when how does do did any end 2025 2026 2027 et pm am
market price between above below more less least most over under""".split())
MONTHS = {m: f"m{i}" for i, ms in enumerate(
    [("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",),
     ("jun", "june"), ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"),
     ("oct", "october"), ("nov", "november"), ("dec", "december")], 1) for m in ms}
NUM_RE = re.compile(r"(?<![a-z0-9.])-?\d+(?:[.,]\d+)?")
WORD_RE = re.compile(r"[a-z0-9]+(?:[.']?[a-z0-9]+)*")


# ---------------------------------------------------------------- Hilfen

def now_utc():
    return datetime.now(timezone.utc)


def read_csv(path):
    return kx.read_csv(path)


def fnum(v):
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def norm_num(s):
    s = s.replace(",", ".")
    try:
        x = float(s)
    except ValueError:
        return s
    return str(int(x)) if x == int(x) else f"{x:g}"


def tokens(text):
    """Woerter (Monate vereinheitlicht, ohne Fuellwoerter) und Zahlen getrennt."""
    t = str(text or "").lower().replace("°", " ").replace("$", " ").replace("%", " ")
    t = re.sub(r"(\d),(\d{3})\b", r"\1\2", t)            # 100,000 -> 100000
    t = re.sub(r"(\d)\s*[-–]\s*(\d)", r"\1 \2", t)          # Bereiche 46-47 -> 46 47
    t = re.sub(r"(\d+(?:\.\d+)?)k\b", lambda m: str(float(m.group(1)) * 1000), t)
    # Tag nach Monatsname ("Dec 31") als Wort "d31", damit Datumsangaben nicht als Schwelle zaehlen
    t = re.sub(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(st|nd|rd|th)?\b",
               lambda m: f"{m.group(1)} d{int(m.group(2))}", t)
    nums = {norm_num(x) for x in NUM_RE.findall(t)}
    nums -= {"2025", "2026", "2027"}
    words = set()
    for w in WORD_RE.findall(t):
        w = MONTHS.get(w, w)
        if w in STOP or NUM_RE.fullmatch(w) or len(w) < 2:
            continue
        words.add(w[:-1] if len(w) > 4 and w.endswith("s") else w)   # einfache Mehrzahl
    return words, nums


def parse_end(s):
    try:
        return kx.parse_utc(s)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- Abruf

def fetch_pm(now):
    """Offene Polymarket-Maerkte mit Ende in (jetzt+1h, jetzt+MAX_DAYS]."""
    params = {"closed": "false", "limit": 100, "include_tag": "true",
              "end_date_min": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "end_date_max": (now + timedelta(days=MAX_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    out, cursor = [], None
    for _ in range(600):
        p = dict(params, **({"after_cursor": cursor} if cursor else {}))
        data = pm_get(f"{GAMMA}/markets/keyset", p)
        if data is None:
            break
        page = data if isinstance(data, list) else (data.get("markets") or data.get("data") or [])
        out.extend(page)
        cursor = None if isinstance(data, list) else data.get("next_cursor")
        if not cursor or not page:
            break
    res = []
    for m in out:
        tags = tags_of(m)
        q = str(m.get("question") or "")
        if "up-or-down" in tags or re.search(r"up or down", q, re.I):
            continue                                     # 5/15-Minuten-Krypto
        if m.get("closed") or m.get("acceptingOrders") is False:
            continue
        res.append(m)
    return res


def pm_record(m, now):
    ev = (m.get("events") or [{}])[0]
    bid, ask = fnum(m.get("bestBid")), fnum(m.get("bestAsk"))
    bid = None if bid is None else round(bid * 100, 2)
    ask = None if ask is None else round(ask * 100, 2)
    mid = round((bid + ask) / 2, 2) if bid and ask and bid < ask else None
    if mid is None:
        try:
            mid = round(float(json.loads(m.get("outcomePrices") or "[]")[0]) * 100, 2)
        except (ValueError, IndexError, TypeError):
            mid = None
    end = m.get("endDate") or ev.get("endDate")
    try:
        first = str(json.loads(m.get("outcomes") or "[]")[0])
    except (ValueError, IndexError, TypeError):
        first = "Yes"
    # Ja-Preis gehoert zum ersten Outcome; bei "A vs. B" ist das Team A, nicht "Yes"
    answer = m.get("groupItemTitle") or (first if first.lower() != "yes" else "Ja")
    text = f"{ev.get('title') or ''} {m.get('question') or ''} {answer if answer != 'Ja' else ''}"
    return {"id": str(m.get("id")), "slug": ev.get("slug") or m.get("slug") or "",
            "event": ev.get("title") or "", "frage": m.get("question") or "", "antwort": answer,
            "kategorie": pm_category(m), "ende": str(end or "")[:16],
            "end_dt": parse_end(end), "bid": bid, "ask": ask, "mid": mid,
            "vol": fnum(m.get("volumeNum") or m.get("volume")) or 0.0,
            "vol24": fnum(m.get("volume24hr")) or 0.0,
            "ans": answer if answer != "Ja" else "",
            "regel": (str(m.get("resolutionSource") or "") + " | " + str(m.get("description") or ""))[:600],
            "text": text}


def fetch_kalshi(now):
    """Offene Kalshi-Maerkte (ohne Kombis) mit Schluss in <= MAX_DAYS Tagen."""
    max_ts = (now + timedelta(days=MAX_DAYS)).timestamp()
    out, cursor = [], None
    for _ in range(400):
        p = {"status": "open", "with_nested_markets": "true", "limit": 200}
        if cursor:
            p["cursor"] = cursor
        data = kx.get_json("/events", p)
        if not data:
            break
        for ev in data.get("events") or []:
            for m in ev.get("markets") or []:
                t = parse_end(m.get("close_time"))
                if t is None or t.timestamp() > max_ts or t < now + timedelta(hours=1):
                    continue
                ticker = str(m.get("ticker") or "")
                if ticker.startswith("KXMVE") or m.get("mve_collection_ticker") or not kx.is_open(m):
                    continue
                out.append((ev, m))
        cursor = data.get("cursor")
        if not cursor:
            break
    return out


def k_record(ev, m):
    bid, ask, mid = kx.yes_quote(m)
    answer = m.get("yes_sub_title") or m.get("subtitle") or "Ja"
    text = f"{ev.get('title') or ''} {m.get('title') or ''} {answer}"
    return {"id": m.get("ticker"), "series": ev.get("series_ticker") or m.get("series_ticker") or "",
            "event_ticker": m.get("event_ticker") or ev.get("event_ticker") or "",
            "event": ev.get("title") or "", "frage": m.get("title") or "", "antwort": answer,
            "kategorie": ev.get("category") or "", "ende": str(m.get("close_time") or "")[:16],
            "end_dt": parse_end(m.get("close_time")), "bid": bid, "ask": ask, "mid": mid,
            "vol": kx.num(m, "volume"), "vol24": kx.num(m, "volume_24h"),
            "ans": "" if str(answer).lower() in ("yes", "ja") else answer,
            "regel": (str(m.get("rules_primary") or "") + " | " + str(m.get("rules_secondary") or ""))[:600],
            "text": text}


# ---------------------------------------------------------------- Matching

class Index:
    """Invertierter Index ueber Woerter; Gewicht = idf (seltene Woerter zaehlen mehr)."""

    def __init__(self, recs):
        self.recs = recs
        self.toks = []
        df = Counter()
        self.ans = []
        for r in recs:
            w, n = tokens(r["text"])
            self.toks.append((w, n))
            self.ans.append(tokens(r.get("ans", ""))[0])
            df.update(w)
        self.n = max(len(recs), 1)
        self.df = df
        self.inv = defaultdict(list)
        cap = max(50, 0.02 * self.n)                  # sehr haeufige Woerter nicht zur Suche
        for i, (w, _) in enumerate(self.toks):
            for x in w:
                if df[x] <= cap:
                    self.inv[x].append(i)

    def idf(self, w, other=None):
        d = self.df.get(w, 0) + (other.df.get(w, 0) if other else 0)
        n = self.n + (other.n if other else 0)
        return math.log((n + 1) / (d + 1)) + 1


def score(wa, na, wb, nb, ia, ib):
    common = wa & wb
    if not common:
        return 0.0, False
    w = lambda x: ia.idf(x, ib) ** 2
    s = sum(w(x) for x in common) / math.sqrt(sum(w(x) for x in wa) * sum(w(x) for x in wb))
    nums_same = na == nb
    if na or nb:
        jac = len(na & nb) / len(na | nb)
        s *= 0.6 + 0.4 * jac                           # andere Zahlen = anderer Markt (Schwelle/Datum)
    return s, nums_same


def best_matches(src, src_idx, dst, dst_idx):
    """Fuer jeden Index in src -> (bester dst-Index, score, zahlen_gleich, zweitbester score)."""
    res = {}
    for i in src:
        wa, na = src_idx.toks[i]
        ea = src_idx.recs[i]["end_dt"]
        cand = set()
        for x in wa:
            cand.update(dst_idx.inv.get(x, ()))
        scored = []
        for j in cand:
            eb = dst_idx.recs[j]["end_dt"]
            if ea and eb and abs((ea - eb).total_seconds()) > MAX_END_DIFF * 86400:
                continue
            wb, nb = dst_idx.toks[j]
            s, same = score(wa, na, wb, nb, src_idx, dst_idx)
            aa, ab = src_idx.ans[i], dst_idx.ans[j]
            if s > 0 and aa and ab:              # beide Seiten nennen eine Antwort (Team, Kandidat, Bereich)
                s *= 0.5 + 0.5 * len(aa & ab) / len(aa | ab)
            if s > 0:
                scored.append((s, j, same))
        if not scored:
            res[i] = (None, 0.0, False, 0.0)
            continue
        scored.sort(reverse=True)
        s, j, same = scored[0]
        res[i] = (j, round(s, 3), same, round(scored[1][0], 3) if len(scored) > 1 else 0.0)
    return res


def kind(s, same, end_diff):
    if s < MIN_SCORE:
        return "kein"
    if s >= 0.6 and same and (end_diff is None or end_diff <= 1.5):
        return "eng"
    if s >= 0.45:
        return "aehnlich"
    return "schwach"


def fav(mid):
    return None if mid is None else max(mid, 100 - mid)


# ---------------------------------------------------------------- Quoten & Ergebnisse

def quote_row(stamp, pid, pm, k, now):
    row = {"zeit": stamp, "pair_id": pid}
    ends = [r["end_dt"] for r in (pm, k) if r and r["end_dt"]]
    if ends:
        row["tage_bis_ende"] = round((min(ends) - now).total_seconds() / 86400, 2)
    if pm:
        row.update({"pm_bid": pm["bid"], "pm_ask": pm["ask"], "pm_mid": pm["mid"],
                    "pm_spread": round(pm["ask"] - pm["bid"], 2) if pm["bid"] and pm["ask"] else "",
                    "pm_vol24": round(pm["vol24"])})
    if k:
        row.update({"k_bid": k["bid"], "k_ask": k["ask"], "k_mid": k["mid"],
                    "k_spread": round(k["ask"] - k["bid"], 2) if k["bid"] and k["ask"] else "",
                    "k_vol24": round(k["vol24"])})
    if pm and k and pm["mid"] is not None and k["mid"] is not None:
        row["diff_pp"] = round(pm["mid"] - k["mid"], 2)
        row["diff_invertiert_pp"] = round(pm["mid"] - (100 - k["mid"]), 2)
        arbs = []
        if pm["ask"] and k["bid"]:
            arbs.append(100 - (pm["ask"] + (100 - k["bid"])))     # Ja Polymarket + Nein Kalshi
        if k["ask"] and pm["bid"]:
            arbs.append(100 - (k["ask"] + (100 - pm["bid"])))     # Ja Kalshi + Nein Polymarket
        if arbs:
            row["arb_ct"] = round(max(arbs), 2)
    return row


def pm_outcome(mid):
    data = pm_get(f"{GAMMA}/markets/{mid}")
    if not data or not data.get("closed"):
        return None
    try:
        p = float(json.loads(data.get("outcomePrices") or "[]")[0])
    except (ValueError, IndexError, TypeError):
        return None
    return 1 if p >= 0.99 else 0 if p <= 0.01 else None


# ---------------------------------------------------------------- Google Sheet

def sheet_tabs(pairs, latest, results, stats_now, now):
    rows, links = [], []
    order = {"eng": 0, "aehnlich": 1, "schwach": 2}
    for p in sorted(pairs, key=lambda p: (order.get(p["typ"], 3), -float(p["score"] or 0))):
        q = latest.get(p["pair_id"])
        if not q:
            continue
        rows.append([p["typ"], fnum(p["score"]), p["quelle"], p["pm_frage"], p["pm_antwort"], fnum(q.get("pm_mid")),
                     p["k_frage"], p["k_antwort"], fnum(q.get("k_mid")), fnum(q.get("diff_pp")),
                     fnum(q.get("diff_invertiert_pp")), fnum(q.get("arb_ct")), fnum(q.get("pm_spread")),
                     fnum(q.get("k_spread")), p["pm_ende"], p["k_ende"], "ja" if p["zahlen_gleich"] == "1" else "nein",
                     fnum(q.get("tage_bis_ende")), p["pm_kategorie"] or p["k_kategorie"],
                     f"https://kalshi.com/markets/{p['k_series'].lower()}" if p["k_series"] else ""])
        links.append(f"https://polymarket.com/event/{p['pm_slug']}" if p["pm_slug"] else "")
    tab1 = {"title": "Kalshi-Match",
            "header": ["Typ", "Score", "Gefunden über", "Polymarket-Frage", "PM-Antwort", "PM Ja %",
                       "Kalshi-Frage", "K-Antwort", "Kalshi Ja %", "Diff pp", "Diff invertiert pp",
                       "Arb ¢ (brutto)", "PM Spread", "K Spread", "Ende PM", "Ende Kalshi",
                       "Zahlen gleich", "Tage bis Ende", "Kategorie", "Kalshi-Link"],
            "rows": rows, "links": links, "link_col": 3,
            "widths": [9, 7, 10, 50, 16, 8, 50, 16, 8, 8, 10, 9, 8, 8, 16, 16, 8, 8, 16, 30],
            "num_cols": {1: "0.00", 5: "0.0", 8: "0.0", 9: "0.0", 10: "0.0", 11: "0.0", 12: "0.0",
                         13: "0.0", 17: "0.0"},
            "posneg_cols": [11], "yesno_cols": [16], "wrap_cols": [3, 6]}

    srows = [["Stand", now.strftime("%Y-%m-%d %H:%M UTC"), "", "", "", "", ""],
             ["", "", "", "", "", "", ""],
             ["Abdeckung (letzter Lauf)", "Kategorie", "Band-Märkte", "eng", "ähnlich", "schwach", "kein Treffer"]]
    for s in sorted(stats_now, key=lambda s: (s["plattform"], -int(s["band_maerkte"]))):
        label = "Polymarket → Kalshi" if s["plattform"] == "polymarket" else "Kalshi → Polymarket"
        srows.append([label, s["kategorie"], int(s["band_maerkte"]), int(s["eng"]), int(s["aehnlich"]),
                      int(s["schwach"]), int(s["kein"])])
    srows += [["", "", "", "", "", "", ""],
              ["Auflösung (Paare mit beiden Ergebnissen)", "Typ", "Paare", "gleich aufgelöst", "Anteil %", "", ""]]
    by_type = defaultdict(lambda: [0, 0])
    ptype = {p["pair_id"]: p["typ"] for p in pairs}
    for r in results:
        b = by_type[ptype.get(r["pair_id"], "?")]
        b[0] += 1
        b[1] += r["gleich"] == "1"
    for t in ("eng", "aehnlich", "schwach"):
        n, g = by_type[t]
        srows.append(["", t, n, g, round(100 * g / n, 1) if n else "", "", ""])
    tab2 = {"title": "Kalshi-Match Statistik", "header": None, "rows": srows,
            "widths": [36, 28, 12, 12, 12, 12, 12], "bold_rows": [0, 2, len(srows) - 4]}
    return [tab1, tab2]


# ---------------------------------------------------------------- Hauptlauf

def main():
    os.makedirs(DIR, exist_ok=True)
    now = now_utc()
    stamp = now.strftime("%Y-%m-%d %H:%M")
    state = {"open": {}}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)

    pm = [pm_record(m, now) for m in fetch_pm(now)]
    ks = [k_record(ev, m) for ev, m in fetch_kalshi(now)]
    print(f"Abruf: {len(pm)} Polymarket-Märkte, {len(ks)} Kalshi-Märkte (Ende <= {MAX_DAYS:.0f} Tage)")
    pm_idx, k_idx = Index(pm), Index(ks)
    pm_by_id = {r["id"]: r for r in pm}
    k_by_id = {r["id"]: r for r in ks}

    in_band = lambda r, minvol: (r["mid"] is not None and BAND_LOW <= fav(r["mid"]) <= BAND_HIGH
                                 and r["vol"] >= minvol)
    pm_band = [i for i, r in enumerate(pm) if in_band(r, PM_MIN_VOL)]
    k_band = [i for i, r in enumerate(ks) if in_band(r, K_MIN_VOL)]
    print(f"Band {BAND_LOW:.0f}-{BAND_HIGH:.0f} %: {len(pm_band)} Polymarket, {len(k_band)} Kalshi")

    m_pk = best_matches(pm_band, pm_idx, ks, k_idx) if ks else {}
    m_kp = best_matches(k_band, k_idx, pm, pm_idx) if pm else {}

    known_pairs = {p["pair_id"]: p for p in read_csv(PAIRS_FILE)}
    known_band = {(b["plattform"], b["id"]) for b in read_csv(BAND_FILE)}
    new_pairs, new_band = {}, []
    stats = defaultdict(Counter)

    def handle(platform, src, i, match):
        j, s, same, _ = match
        r = src[i]
        if platform == "polymarket":
            p_rec, k_rec = r, (ks[j] if j is not None else None)
        else:
            k_rec, p_rec = r, (pm[j] if j is not None else None)
        diff = (abs((p_rec["end_dt"] - k_rec["end_dt"]).total_seconds()) / 86400
                if p_rec and k_rec and p_rec["end_dt"] and k_rec["end_dt"] else None)
        t = kind(s, same, diff) if j is not None else "kein"
        cat = r["kategorie"] or "?"
        stats[(platform, cat)][t] += 1
        stats[(platform, cat)]["band"] += 1
        pid = f"{p_rec['id']}|{k_rec['id']}" if t != "kein" else ""
        if (platform, r["id"]) not in known_band:
            new_band.append({"erfasst_am": stamp, "plattform": platform, "id": r["id"], "event": r["event"],
                             "frage": r["frage"], "antwort": r["antwort"], "kategorie": r["kategorie"],
                             "ende": r["ende"], "fav_prozent": fav(r["mid"]), "volumen": round(r["vol"]),
                             "bester_score": s, "typ": t, "pair_id": pid})
            known_band.add((platform, r["id"]))
        if not pid:
            return
        if pid in known_pairs:
            if known_pairs[pid]["quelle"] != platform and known_pairs[pid]["quelle"] != "beide":
                known_pairs[pid]["quelle"] = "beide"
            return
        if pid in new_pairs:
            if new_pairs[pid]["quelle"] != platform:
                new_pairs[pid]["quelle"] = "beide"
            return
        new_pairs[pid] = {
            "erfasst_am": stamp, "pair_id": pid, "quelle": platform, "score": s, "typ": t,
            "zahlen_gleich": int(same), "ende_diff_tage": "" if diff is None else round(diff, 2),
            "pm_id": p_rec["id"], "pm_slug": p_rec["slug"], "pm_event": p_rec["event"],
            "pm_frage": p_rec["frage"], "pm_antwort": p_rec["antwort"], "pm_ende": p_rec["ende"],
            "pm_kategorie": p_rec["kategorie"], "pm_regel": p_rec["regel"],
            "k_ticker": k_rec["id"], "k_series": k_rec["series"], "k_event": k_rec["event"],
            "k_frage": k_rec["frage"], "k_antwort": k_rec["antwort"], "k_ende": k_rec["ende"],
            "k_kategorie": k_rec["kategorie"], "k_regel": k_rec["regel"]}

    for i, mt in m_pk.items():
        handle("polymarket", pm, i, mt)
    for i, mt in m_kp.items():
        handle("kalshi", ks, i, mt)

    if new_band:
        orderbook.csv_append(BAND_FILE, BAND_FIELDS, new_band)
    if new_pairs:
        orderbook.csv_append(PAIRS_FILE, PAIR_FIELDS, list(new_pairs.values()))
    all_pairs = list(known_pairs.values()) + list(new_pairs.values())
    if any(p["quelle"] == "beide" for p in known_pairs.values()):
        with open(PAIRS_FILE, "w", newline="", encoding="utf-8") as f:   # "quelle" aktualisieren
            w = csv.DictWriter(f, fieldnames=PAIR_FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(all_pairs)

    # Quoten aller offenen Paare; Paare, deren Maerkte verschwunden sind -> Ergebnis abwarten
    for p in new_pairs.values():
        state["open"][p["pair_id"]] = {"pm_id": p["pm_id"], "k_ticker": p["k_ticker"]}
    quotes, finished = [], []
    for pid, o in state["open"].items():
        p_rec, k_rec = pm_by_id.get(o["pm_id"]), k_by_id.get(o["k_ticker"])
        if p_rec or k_rec:
            quotes.append(quote_row(stamp, pid, p_rec, k_rec, now))
        if not p_rec or not k_rec:
            finished.append(pid)
    if quotes:
        orderbook.csv_append(QUOTES_FILE, QUOTE_FIELDS, quotes)

    # Ergebnisse: beide Seiten muessen abgerechnet sein
    done_ids = {r["pair_id"] for r in read_csv(RESULTS_FILE)}
    k_res = kx.fetch_markets([state["open"][pid]["k_ticker"] for pid in finished]) if finished else {}
    results = []
    for pid in finished:
        o = state["open"][pid]
        pr = pm_outcome(o["pm_id"]) if o["pm_id"] not in pm_by_id else None
        km = k_res.get(o["k_ticker"])
        kr = kx.result_of(km) if km else None
        if pr is not None:
            o["pm_ergebnis"] = pr
        if kr is not None:
            o["k_ergebnis"] = kr
        if "pm_ergebnis" in o and "k_ergebnis" in o and pid not in done_ids:
            results.append({"pair_id": pid, "pm_ergebnis": o["pm_ergebnis"], "k_ergebnis": o["k_ergebnis"],
                            "gleich": int(o["pm_ergebnis"] == o["k_ergebnis"]), "erkannt_am": stamp})
    if results:
        orderbook.csv_append(RESULTS_FILE, RESULT_FIELDS, results)
    for r in results:
        state["open"].pop(r["pair_id"], None)
    cutoff = (now - timedelta(days=45)).strftime("%Y-%m-%d")       # nie abgerechnete Paare aufgeben
    ptime = {p["pair_id"]: p["erfasst_am"] for p in all_pairs}
    for pid in [pid for pid in state["open"] if ptime.get(pid, stamp) < cutoff]:
        state["open"].pop(pid)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=0, sort_keys=True)

    stats_now = [{"zeit": stamp, "plattform": pl, "kategorie": cat, "band_maerkte": c["band"],
                  "eng": c["eng"], "aehnlich": c["aehnlich"], "schwach": c["schwach"], "kein": c["kein"]}
                 for (pl, cat), c in stats.items()]
    if stats_now:
        orderbook.csv_append(STATS_FILE, STATS_FIELDS, stats_now)

    for pl in ("polymarket", "kalshi"):
        tot = Counter()
        for (p_, _), c in stats.items():
            if p_ == pl:
                tot.update(c)
        print(f"{pl}: {tot['band']} Band-Märkte -> eng {tot['eng']}, ähnlich {tot['aehnlich']}, "
              f"schwach {tot['schwach']}, kein Treffer {tot['kein']}")
    print(f"{len(new_pairs)} neue Paare, {len(quotes)} Quoten, {len(results)} Ergebnisse, "
          f"{len(state['open'])} Paare offen")
    for p in sorted(new_pairs.values(), key=lambda p: -p["score"])[:15]:
        print(f"  [{p['typ']} {p['score']}] PM: {p['pm_frage'][:70]} ({p['pm_antwort'][:20]})"
              f"  <->  K: {p['k_frage'][:70]} ({p['k_antwort'][:20]})")

    if gsheet.enabled():
        try:
            latest = {q["pair_id"]: q for q in quotes}
            open_pairs = [p for p in all_pairs if p["pair_id"] in latest]
            gsheet.write_tables(sheet_tabs(open_pairs, latest, read_csv(RESULTS_FILE), stats_now, now))
        except Exception as ex:
            print("Google-Sheet-Fehler:", ex)


if __name__ == "__main__":
    main()
