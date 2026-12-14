"""
Endspurt-Kaufsimulation (Paper Trading, es werden KEINE Orders abgeschickt).

Regel, die simuliert wird:
  - Universum: jeder Markt, den der Endspurt-Scanner neu erfasst (data/endgame_markets.csv)
    und dessen Favorit beim ersten Check bei 65-75 % liegt (erster_preis).
  - Ab dem ersten Check wird der Markt 24 Stunden lang stuendlich geprueft (Workflow endgame_sim.yml).
  - Kaufbedingungen bei einem Check (Seite = Favorit beim ersten Check):
        Mid des Favoriten weiterhin 65-75 %, noch mindestens 1 Tag bis Ende,
        Markt offen und nicht von UMA vorgeschlagen,
        Spread <= Schwelle, 100 $ innerhalb von best Ask + 3 ¢ fuellbar.
  - Simulierter Kauf beim ERSTEN Check, an dem die Bedingungen erfuellt sind - getrennt fuer jede
    Spread-Schwelle (1, 2, 3, 5 ¢). Hauptregel ist 3 ¢. Kaufpreis = echter Durchschnittspreis fuer
    100 $ aus dem Orderbuch + geschaetzte Taker-Gebuehr. Gehalten bis zur Aufloesung.

Dateien (vom Workflow committed):
  data/sim_checks_JJJJ-MM.csv - jede stuendliche Pruefung jedes beobachteten Markts (Orderbuch des
                                Favoriten, Spread, Gebuehr, welche Schwellen erfuellt waeren)
  data/sim_trades.csv         - simulierte Kaeufe: eine Zeile je Markt und Spread-Schwelle
  data/sim_summary.csv        - Auswertung je Schwelle (alle Trades / ein Markt pro Event)
  data/sim_state.json         - welche Maerkte beobachtet werden und was schon gekauft ist
Ergebnisse kommen aus data/endgame_results.csv (schreibt der Endspurt-Scanner).
"""
import json
import os
from datetime import datetime, timedelta, timezone

import exa_tracker as et
import endgame
import orderbook

STATE_FILE = os.path.join("data", "sim_state.json")
TRADES_FILE = os.path.join("data", "sim_trades.csv")
SUMMARY_FILE = os.path.join("data", "sim_summary.csv")


def env(name, default):
    return orderbook.env_float(name, default)


SIM_START = os.environ.get("SIM_START") or "2026-12-14 06:00"   # UTC, nur Maerkte ab hier
BAND_LOW = env("SIM_BAND_LOW", 65)
BAND_HIGH = env("SIM_BAND_HIGH", 75)
WINDOW_H = env("SIM_WINDOW_H", 24)          # so lange nach dem ersten Check wird geprueft
MIN_DAYS_LEFT = env("SIM_MIN_DAYS_LEFT", 1)  # nie am letzten Tag kaufen
STAKE = env("SIM_STAKE", 100)                # simulierter Einsatz in $
FILL_WINDOW = env("SIM_FILL_WINDOW", 3)      # 100 $ muessen bis best Ask + X ¢ fuellbar sein
THRESHOLDS = [1, 2, 3, 5]                    # Spread-Schwellen in ¢
MAIN = 3                                     # Hauptregel

CHECK_FIELDS = (["zeit", "market_id", "event_slug", "stunde", "tage_bis_ende", "seite", "uma_status",
                 "nimmt_orders", "mid_fav", "gamma_fav"]
                + orderbook.PROFILE_FIELDS
                + ["fill_100", "fee_rate", "fee_ct", "einstand_ct", "fee_raw", "tags", "im_band", "tage_ok"]
                + [f"kauf_{t}ct" for t in THRESHOLDS])
TRADE_FIELDS = ["zeit", "market_id", "event", "event_slug", "frage", "antwort", "enddatum", "kategorie",
                "seite", "schwelle_ct", "hauptregel", "stunde", "tage_bis_ende", "mid_fav", "best_bid",
                "best_ask", "spread_ct", "fill_100", "fee_rate", "fee_ct", "einstand_ct", "anteile",
                "einsatz_usd"]
SUMMARY_FIELDS = ["stand", "variante", "schwelle_ct", "trades", "aufgeloest", "offen", "treffer_pct",
                  "avg_mid", "avg_einstand", "rendite_pct", "gewinn_usd", "nie_gekauft"]

# Taker-Gebuehr laut docs.polymarket.com/trading/fees (Stand Dez. 2026): fee = Anteile x Rate x p x (1-p).
# Die Kategorie wird aus den Tags geschaetzt; Rohdaten (fee_raw, tags) werden mitgespeichert,
# damit die Auswertung spaeter mit echten Raten neu rechnen kann.
FEE_RULES = [
    ({"geopolitics"}, 0.0),
    ({"elections", "election"}, 0.05),
    ({"sports", "esports", "finance", "stocks", "earnings", "tech", "ai"}, 0.05),
    ({"crypto", "economy", "economics", "fed", "inflation", "mentions", "culture", "pop-culture",
      "movies", "music", "celebrities", "weather", "politics"}, 0.01),
]
FEE_DEFAULT = 0.05


def now_utc():
    return datetime.now(timezone.utc)


def parse_utc(s):
    return datetime.strptime(s[:16], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=0, sort_keys=True)


def checks_file(now):
    return os.path.join("data", f"sim_checks_{now:%Y-%m}.csv")


def fee_rate(m, tags):
    if m.get("feesEnabled") is False:
        return 0.0
    for keys, rate in FEE_RULES:
        if tags & keys:
            return rate
    return FEE_DEFAULT


def fee_cents(rate, price_ct):
    q = price_ct / 100
    return round(100 * rate * q * (1 - q), 3)


def register(state, now):
    """Neue Maerkte aus dem Endspurt-Scanner aufnehmen (Favorit 65-75 % beim ersten Check)."""
    start = parse_utc(SIM_START)
    added = 0
    for x in et.read_csv(endgame.MARKETS_FILE):
        mid = x["market_id"]
        if mid in state:
            continue
        try:
            t, p = parse_utc(x["erfasst_am"]), float(x["erster_preis"])
        except (KeyError, ValueError):
            continue
        if t < start or now - t > timedelta(hours=WINDOW_H):
            continue
        fav = max(p, 100 - p)
        if not (BAND_LOW <= fav <= BAND_HIGH):
            continue
        state[mid] = {"start": x["erfasst_am"], "seite": "ja" if p >= 50 else "nein", "fav0": fav,
                      "event": x.get("event", ""), "event_slug": x.get("event_slug", ""),
                      "frage": x.get("frage", ""), "antwort": x.get("antwort", ""),
                      "enddatum": x.get("enddatum", ""), "kategorie": x.get("kategorie", ""),
                      "gekauft": {}, "fertig": False}
        added += 1
    return added


def check_market(mid, s, m, now):
    """Eine stuendliche Pruefung. Rueckgabe: (Zeile fuer sim_checks, Liste neuer Trades)."""
    stamp = now.strftime("%Y-%m-%d %H:%M")
    hours = round((now - parse_utc(s["start"])).total_seconds() / 3600, 2)
    side = s["seite"]
    row = {k: "" for k in CHECK_FIELDS}
    row.update({"zeit": stamp, "market_id": mid, "event_slug": s["event_slug"], "stunde": hours, "seite": side})
    if not m:
        row["uma_status"] = "nicht_gefunden"
        return row, []
    d = endgame.days_left(m, now)
    status = str(m.get("umaResolutionStatus") or "").lower()
    accepting = not m.get("closed") and m.get("acceptingOrders") is not False
    yp = et.yes_price(m)
    row.update({"tage_bis_ende": "" if d is None else round(d, 2), "uma_status": status,
                "nimmt_orders": int(accepting),
                "gamma_fav": "" if yp is None else round(100 * (yp if side == "ja" else 1 - yp), 1)})
    tags = endgame.tags_of(m)
    rate = fee_rate(m, tags)
    row["fee_rate"] = rate
    row["fee_raw"] = json.dumps({k: v for k, v in m.items() if "fee" in k.lower()}, ensure_ascii=False)[:300]
    row["tags"] = ";".join(sorted(tags))[:300]

    books = orderbook.books_of(m) if accepting else None
    if books is None:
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
    fee = fee_cents(rate, fill_avg if fill_avg else best_ask)
    in_band = BAND_LOW <= mid_fav <= BAND_HIGH
    days_ok = d is not None and d >= MIN_DAYS_LEFT and status not in ("proposed", "disputed", "resolved")
    row.update({"mid_fav": mid_fav, "fill_100": "" if fill_avg is None else fill_avg, "fee_ct": fee,
                "einstand_ct": "" if fill_avg is None else round(fill_avg + fee, 3),
                "im_band": int(in_band), "tage_ok": int(days_ok)})

    trades = []
    for t in THRESHOLDS:
        ok = in_band and days_ok and fill_avg is not None and spread <= t + 1e-9
        row[f"kauf_{t}ct"] = int(ok)
        if ok and str(t) not in s["gekauft"]:
            cost = fill_avg + fee
            s["gekauft"][str(t)] = stamp
            trades.append({
                "zeit": stamp, "market_id": mid, "event": s["event"], "event_slug": s["event_slug"],
                "frage": s["frage"], "antwort": s["antwort"], "enddatum": s["enddatum"],
                "kategorie": s["kategorie"], "seite": side, "schwelle_ct": t, "hauptregel": int(t == MAIN),
                "stunde": hours, "tage_bis_ende": round(d, 2), "mid_fav": mid_fav,
                "best_bid": round(best_bid, 2), "best_ask": round(best_ask, 2), "spread_ct": spread,
                "fill_100": fill_avg, "fee_rate": rate, "fee_ct": fee, "einstand_ct": round(cost, 3),
                "anteile": round(STAKE / (cost / 100), 4), "einsatz_usd": STAKE})
    return row, trades


# ---------------------------------------------------------------- Auswertung

def summarize(state, now):
    trades = et.read_csv(TRADES_FILE)
    results = {x["market_id"]: x["ergebnis"] for x in et.read_csv(endgame.RESULTS_FILE)}
    universe = [mid for mid, s in state.items()]
    out = []
    for variant in ("alle", "ein_markt_pro_event"):
        for t in THRESHOLDS:
            tt = [x for x in trades if x["schwelle_ct"] == str(t)]
            if variant == "ein_markt_pro_event":
                best = {}
                for x in tt:   # je Event der hoechste Favorit (Mid beim Kauf)
                    k = x["event_slug"] or x["market_id"]
                    if k not in best or float(x["mid_fav"]) > float(best[k]["mid_fav"]):
                        best[k] = x
                tt = list(best.values())
            done, pnl, wins = 0, 0.0, 0
            for x in tt:
                r = results.get(x["market_id"])
                if r not in ("0", "1"):
                    continue
                won = (r == "1") == (x["seite"] == "ja")
                done += 1
                wins += won
                pnl += float(x["anteile"]) * (1.0 if won else 0.0) - float(x["einsatz_usd"])
            stake = sum(float(x["einsatz_usd"]) for x in tt
                        if results.get(x["market_id"]) in ("0", "1"))
            bought = {x["market_id"] for x in trades if x["schwelle_ct"] == str(t)}
            ended = [mid for mid in universe if state[mid]["fertig"]]
            out.append({
                "stand": now.strftime("%Y-%m-%d %H:%M"), "variante": variant, "schwelle_ct": t,
                "trades": len(tt), "aufgeloest": done, "offen": len(tt) - done,
                "treffer_pct": round(100 * wins / done, 1) if done else "",
                "avg_mid": round(sum(float(x["mid_fav"]) for x in tt) / len(tt), 2) if tt else "",
                "avg_einstand": round(sum(float(x["einstand_ct"]) for x in tt) / len(tt), 2) if tt else "",
                "rendite_pct": round(100 * pnl / stake, 1) if stake else "",
                "gewinn_usd": round(pnl, 2),
                "nie_gekauft": len([mid for mid in ended if mid not in bought])})
    with open(SUMMARY_FILE, "w", newline="", encoding="utf-8") as f:
        import csv
        w = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
        w.writeheader()
        w.writerows(out)
    return out


def main():
    now = now_utc()
    state = load_state()
    added = register(state, now)
    active = {mid: s for mid, s in state.items() if not s["fertig"]}
    # Beobachtung nach 24 h beenden
    for mid, s in list(active.items()):
        if now - parse_utc(s["start"]) > timedelta(hours=WINDOW_H, minutes=30):
            s["fertig"] = True
            del active[mid]
    markets = et.fetch_markets(list(active)) if active else {}
    rows, trades = [], []
    for mid, s in active.items():
        row, new = check_market(mid, s, markets.get(mid), now)
        rows.append(row)
        trades.extend(new)
        if len(s["gekauft"]) == len(THRESHOLDS):
            s["fertig"] = True   # alle Schwellen gekauft - nichts mehr zu tun
    if rows:
        orderbook.csv_append(checks_file(now), CHECK_FIELDS, rows)
    if trades:
        orderbook.csv_append(TRADES_FILE, TRADE_FIELDS, trades)
    save_state(state)
    summary = summarize(state, now)
    main_buys = [x for x in trades if x["hauptregel"]]
    print(f"{added} neue Maerkte, {len(active)} beobachtet, {len(rows)} Pruefungen, "
          f"{len(trades)} simulierte Kaeufe ({len(main_buys)} mit Hauptregel {MAIN} ¢)")
    for x in summary:
        print(x)


if __name__ == "__main__":
    main()
