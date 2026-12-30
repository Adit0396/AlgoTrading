#!/usr/bin/env python3
"""Live paper test (India): the Stocks in Play ORB at a Rs 10,000 account, in real time.

Paper only. This script never places, stages or drafts an order; it publishes the orders a person
would place and then checks what real prices would have done with them.

The rule (the version that survived costs in live_check.py: stop 25% of ATR, buying only):
  1. Before the open (prep): from the Nifty 500, keep stocks averaging 500,000+ shares a day, with
     a 14-day ATR of Rs 10+ and a last close of Rs 50+.
  2. At 9:30 India time (picks): the 15-minute opening range (9:15 to 9:30). Keep stocks whose volume
     from 9:20 to 9:30 is at least their 14-day average for those minutes (relative volume >= 100%),
     rank by relative volume, take the top 3 (one per company). Buy only those whose range closed
     higher than it opened (green); the others would be shorts and are skipped.
  3. Orders for each: a stop-loss BUY (SL, Intraday) with trigger at the range high and a limit
     0.3% above it; once filled, a SELL SL-M at trigger - 25% of ATR; close at 15:15 if still open.
     Size: lose Rs 100 (1% of Rs 10,000) at the stop, at most Rs 16,666 of stock (5x leverage, 3 trades).
  4. After the close (settle): 1-minute bars decide each order, counting only prices after the picks
     were published (a real person can't act sooner). Fills 0.05% worse than the order price
     (never above the limit), Zerodha's intraday charges. The same orders placed the instant the
     range closed are also scored ("ideal"), so the cost of the delay shows.

Files in paper-data-india/: prep/DATE.json, picks/DATE.json, trades.csv, summary.json, sheet_paper.json.
The picks step is started by a commit to the paper-go branch (a Claude scheduled task pushes one at
9:31 India time), because GitHub starts scheduled runs hours late. If the NTFY_TOPIC environment variable is set, each day's orders are also sent to that ntfy.sh topic.

Usage:
  python3 paper.py --repo day-trader-skill prep
  python3 paper.py --repo day-trader-skill picks
  python3 paper.py settle            # every published day not settled yet (Yahoo keeps 7 days of 1-min bars)
  python3 paper.py sheet             # rebuild summary.json and sheet_paper.json only
"""

import argparse
import csv
import datetime
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from live_check import CAPITAL, charges, size  # noqa: E402

OUT = os.environ.get("PAPER_OUT") or os.path.join(HERE, "paper-data-india")
IST = datetime.timedelta(hours=5, minutes=30)
STOP_ATR = 0.25
LIMIT_BUFFER = 0.003
SLIP = 0.0005
TOP = 3
RANGE_END = 9 * 60 + 30          # the range is 9:15 to 9:30
FLAT = 15 * 60 + 15              # close by 15:15 (Zerodha squares off at 15:20 for Rs 59 an order)
LATEST_PUBLISH = 10 * 60 + 30    # picks published after 10:30 are recorded as missed, not traded
LIVE_FROM = "9999-12-31"         # real orders stopped 30 Dec 2026 (owner: "stop playing with real money"); alerts say PAPER
LIVE_CAPITAL = 1000              # the real account, from LIVE_FROM: one order a day, small
LIVE_RISK = 20                   # rupees lost at the stop (before charges and slippage)
LIVE_MAX_VALUE = LIVE_CAPITAL * 5  # Zerodha intraday leverage
FIELDS = ["date", "symbol", "name", "rel_vol", "status", "published", "trigger", "limit", "stop", "qty",
          "entry", "entry_time", "exit", "exit_time", "outcome", "entry_slip_pct", "gross", "charges", "net",
          "ideal_outcome", "ideal_net"]


# ---------------------------------------------------------------- prices and orders

def tick(price):
    """A tick that is valid on NSE at this price (a multiple of the exchange's own tick for the band)."""
    for limit, t in ((1000, 0.05), (5000, 0.10), (10000, 0.50), (20000, 1.0)):
        if price < limit:
            return t
    return 5.0


def round_up(price):
    t = tick(price)
    return round(math.ceil(price / t - 1e-9) * t, 2)


def round_down(price):
    t = tick(price)
    return round(math.floor(price / t + 1e-9) * t, 2)


def order_for(b0, atr):
    """Trigger, limit and stop (rupees) and quantity for a long breakout of the range bar b0."""
    trigger = round_up(b0["h"])
    limit = round_up(trigger * (1 + LIMIT_BUFFER))
    stop = round_down(trigger - STOP_ATR * atr)
    return trigger, limit, stop, size(trigger, trigger - stop)


def ist_now():
    return datetime.datetime.utcnow() + IST


def hhmm(minute):
    return "%02d:%02d" % (minute // 60, minute % 60)


# ---------------------------------------------------------------- settle on 1-minute bars

def simulate(bars, start, trigger, limit, stop):
    """bars: {minute of day: {o,h,l,c}} (1-minute bars, minute = bar start). The buy-stop is live from
    `start`. -> dict(outcome, entry, entry_min, exit, exit_min) or {"outcome": "not triggered"}."""
    mins = sorted(m for m in bars if start <= m < FLAT)
    entry = entry_min = None
    for i, m in enumerate(mins):
        b = bars[m]
        if entry is None:
            if b["h"] < trigger:
                continue
            want = max(trigger, b["o"])
            if want > limit:                    # jumped past the limit: it waits as a limit buy at `limit`
                if b["l"] > limit:
                    continue
                want = limit
            entry, entry_min = min(limit, want * (1 + SLIP)), m
            if b["c"] <= stop:                  # fell through the stop in the same minute
                return {"outcome": "stop", "entry": entry, "entry_min": m, "exit": stop * (1 - SLIP), "exit_min": m}
            continue
        if b["l"] <= stop:
            return {"outcome": "stop", "entry": entry, "entry_min": entry_min,
                    "exit": min(stop, b["o"]) * (1 - SLIP), "exit_min": m}
    if entry is None:
        return {"outcome": "not triggered"}
    last = max(m for m in mins)
    return {"outcome": "closed 15:15", "entry": entry, "entry_min": entry_min,
            "exit": bars[last]["c"] * (1 - SLIP), "exit_min": last + 1}


def net_of(qty, r):
    if "entry" not in r:
        return 0.0, 0.0, 0.0
    buy, sell = qty * r["entry"], qty * r["exit"]
    gross = sell - buy
    ch = charges(buy, sell)
    return gross, ch, gross - ch


def minute_bars(text, iso):
    """Yahoo 1-minute chart JSON -> {minute of day (IST): bar} for the date iso."""
    res = json.loads(text)["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    out = {}
    for i, ts in enumerate(res.get("timestamp") or []):
        t = datetime.datetime.utcfromtimestamp(ts) + IST
        if t.strftime("%Y-%m-%d") != iso:
            continue
        o, h, l, c = (q[k][i] for k in ("open", "high", "low", "close"))
        if None in (o, h, l, c):
            continue
        out[t.hour * 60 + t.minute] = {"o": o, "h": h, "l": l, "c": c}
    return out


def fetch_minutes(sym):
    from forward_test_india import UA
    last = None
    for host in ("query2", "query1"):
        url = "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=7d&interval=1m" % (host, urllib.parse.quote(sym + ".NS"))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2)
    raise RuntimeError("no 1-minute chart for %s: %s" % (sym, last))


def settle_day(picks, fetch=fetch_minutes):
    """Trade rows for one published day."""
    rows = []
    pub = picks.get("published_min")
    for p in picks.get("picks", []):
        row = {k: "" for k in FIELDS}
        row.update(date=picks["date"], symbol=p["symbol"], name=p.get("name", ""), rel_vol=p.get("rel_vol", ""),
                   status=p["status"], published=hhmm(pub) if pub else "")
        if p["status"] != "order":
            rows.append(row)
            continue
        bars = minute_bars(fetch(p["symbol"]), picks["date"])
        row.update(trigger=p["trigger"], limit=p["limit"], stop=p["stop"], qty=p["qty"])
        real = simulate(bars, max(pub, RANGE_END), p["trigger"], p["limit"], p["stop"])
        ideal = simulate(bars, RANGE_END, p["trigger"], p["limit"], p["stop"])
        gross, ch, net = net_of(p["qty"], real)
        row.update(outcome=real["outcome"], ideal_outcome=ideal["outcome"],
                   ideal_net=round(net_of(p["qty"], ideal)[2], 2))
        if "entry" in real:
            row.update(entry=round(real["entry"], 2), entry_time=hhmm(real["entry_min"]), exit=round(real["exit"], 2),
                       exit_time=hhmm(real["exit_min"]), gross=round(gross, 2), charges=round(ch, 2), net=round(net, 2),
                       entry_slip_pct=round((real["entry"] / p["trigger"] - 1) * 100, 3))
        rows.append(row)
    if not picks.get("picks"):
        row = {k: "" for k in FIELDS}
        row.update(date=picks["date"], status=picks.get("note") or "no stocks qualified",
                   published=hhmm(pub) if pub else "")
        rows.append(row)
    return rows


# ---------------------------------------------------------------- prep and picks (network)

def market_bits(repo):
    import research as rs
    m = rs.MARKETS["in"]
    tm = rs.fi.nse_timemachine(repo)
    universe = rs.fi.load_universe(os.path.join(HERE, m["state"]))
    return rs, m, tm, dict(universe), [s for s, _ in universe]


def prep(repo, today):
    import strategies as st
    rs, m, tm, names, syms = market_bits(repo)
    sp = m["sip"]
    charts, failed = rs.load_charts(m, tm, syms, lambda s: rs.fi.fetch_chart(tm, s), 4, 0.25, 30)
    keep = {}
    for sym, days in charts.items():
        s = st.prior_stats(days, today, vol_bars=sp["vol_bars"])
        if s and s["avg_first_vol"] and s["avg_vol"] >= sp["min_avg_vol"] and s["atr"] >= sp["min_atr"] \
                and s["prev_close"] >= sp["min_price"]:
            keep[sym] = {k: round(v, 4) for k, v in s.items()}
    os.makedirs(os.path.join(OUT, "prep"), exist_ok=True)
    with open(os.path.join(OUT, "prep", today + ".json"), "w") as fh:
        json.dump({"date": today, "made": ist_now().strftime("%H:%M"), "failed": len(failed), "stocks": keep}, fh)
    print("prep %s: %d of %d stocks qualify (%d charts failed)" % (today, len(keep), len(syms), len(failed)))


def choose(charts, today, names, sp):
    """The rule's top TOP by relative volume -> [(rel, sym, D, stats)]."""
    import research as rs
    import strategies as st
    return st.stocks_in_play_picks(charts, today, sp["min_price"], sp["min_avg_vol"], sp["min_atr"], names,
                                   rs.ft.one_per_company, top=TOP, range_bars=sp["range_bars"], vol_bars=sp["vol_bars"])


def broke_out_early(sym, iso, trigger, now_min, fetch):
    """True/False: did the price reach the trigger between 9:30 and now, on 1-minute bars (the one
    still forming included)? None if the bars are missing or stop more than 3 minutes ago."""
    try:
        bars = minute_bars(fetch(sym), iso)
    except Exception as e:  # noqa: BLE001
        print("no 1-minute check for %s: %s" % (sym, e))
        return None
    since = [m for m in bars if RANGE_END <= m < now_min]
    if any(bars[m]["h"] >= trigger for m in since):
        return True
    return False if since and max(since) >= now_min - 3 else None


def describe(chosen, names, now_min, sp, today, fetch=fetch_minutes):
    out = []
    for rel, sym, D, stats in chosen:
        import strategies as st
        b0 = st.opening_bar(D, sp["range_bars"])
        p = {"symbol": sym, "name": names.get(sym, ""), "rel_vol": round(rel, 2), "range_high": b0["h"],
             "range_low": b0["l"], "open": b0["o"], "atr": round(stats["atr"], 2)}
        if b0["c"] < b0["o"]:
            p["status"] = "skip: range fell (would be a short)"
        else:
            trigger, limit, stop, qty = order_for(b0, stats["atr"])
            p.update(trigger=trigger, limit=limit, stop=stop, qty=qty, value=round(qty * trigger),
                     risk=round(qty * (trigger - stop)))
            # 5-minute bar i closes at 9:15 + 5(i+1); the minutes since the last closed one need 1-minute bars
            seen = [i for i in sorted(D) if i >= sp["range_bars"] and 9 * 60 + 15 + 5 * (i + 1) <= now_min
                    and D[i]["h"] >= trigger]
            if qty == 0:
                p["status"] = "skip: share price too high for the account"
            else:
                early = True if seen else broke_out_early(sym, today, trigger, now_min, fetch)
                p["status"] = "skip: already broke out before the alert" if early else "order"
                if early is None:
                    p["unchecked"] = True       # paper only: live_order never uses it
        out.append(p)
    return out


def live_order(picks):
    """The day's one real order for the Rs 1,000 account: the first order with a quantity that fits
    and a confirmed "hasn't broken out yet"."""
    if picks["date"] < LIVE_FROM:
        return None
    for p in picks.get("picks", []):
        if p["status"] != "order" or p.get("unchecked"):
            continue
        dist = p["trigger"] - p["stop"]
        qty = min(int(LIVE_RISK // dist), int(LIVE_MAX_VALUE // p["limit"])) if dist > 0 else 0
        if qty > 0:
            return {"symbol": p["symbol"], "name": p.get("name", ""), "qty": qty, "trigger": p["trigger"],
                    "limit": p["limit"], "stop": p["stop"], "value": round(qty * p["trigger"]),
                    "risk": round(qty * dist)}
    return None


def alert_text(picks):
    live = picks["date"] >= LIVE_FROM
    if live:
        lo = picks.get("live") if "live" in picks else live_order(picks)
        lines = ["LIVE (Rs %s account) ORB %s, %s IST" % (format(LIVE_CAPITAL, ","), picks["date"], hhmm(picks["published_min"]))]
        if lo:
            lines.append("BUY %s %d sh, Intraday, SL: trigger %.2f, limit %.2f. Once filled: SELL SL-M trigger %.2f. "
                         "Close by 3:15 PM IST. About Rs %d of stock, Rs %d at risk."
                         % (lo["symbol"], lo["qty"], lo["trigger"], lo["limit"], lo["stop"], lo["value"], lo["risk"]))
        else:
            lines.append("No real order today.")
        rest = [p["symbol"] for p in picks.get("picks", []) if p["status"] == "order" and (not lo or p["symbol"] != lo["symbol"])]
        if rest:
            lines.append("Paper only, don't place: " + ", ".join(rest))
        return "\n".join(lines)
    head = "%s ORB %s, %s IST" % ("LIVE" if live else "PAPER (practise, don't place)", picks["date"], hhmm(picks["published_min"]))
    lines = [head]
    n = 0
    for p in picks["picks"]:
        if p["status"] != "order":
            lines.append("- %s: %s" % (p["symbol"], p["status"][6:]))
            continue
        n += 1
        lines.append("%d) BUY %s %d sh, Intraday, SL: trigger %.2f, limit %.2f. Once filled: SELL SL-M trigger %.2f. "
                     "Close by 3:15 PM IST." % (n, p["symbol"], p["qty"], p["trigger"], p["limit"], p["stop"]))
    if not n:
        lines.append("No orders today.")
    return "\n".join(lines)


def notify(text):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    try:
        req = urllib.request.Request("https://ntfy.sh/" + topic, data=text.encode("utf-8"),
                                     headers={"Title": "ORB orders", "Priority": "high"})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:  # noqa: BLE001
        print("ntfy failed:", e)


def picks_mode(repo, today, as_of=None, late=False):
    path = os.path.join(OUT, "picks", today + ".json")
    if os.path.exists(path):
        print("picks for %s already published" % today)
        return 0
    rs, m, tm, names, syms = market_bits(repo)
    sp = m["sip"]
    if as_of is None and ist_now().hour < 9:
        print("too early: %s India time" % ist_now().strftime("%H:%M"))
        return 0
    while as_of is None and (ist_now().hour * 60 + ist_now().minute < RANGE_END or (
            ist_now().hour * 60 + ist_now().minute == RANGE_END and ist_now().second < 40)):
        time.sleep(10)                          # started between 9:00 and 9:30: wait for the range to close
    pp = os.path.join(OUT, "prep", today + ".json")
    short = list(json.load(open(pp))["stocks"]) if os.path.exists(pp) else syms
    charts, failed = rs.load_charts(m, tm, short + ["NIFTYBEES"], lambda s: rs.fi.fetch_chart(tm, s), 8, 0.1, 10)
    ref = charts.pop("NIFTYBEES", {})
    if today not in ref:
        print("no NSE session on %s (holiday?)" % today)
        return 0
    now = ist_now()
    now_min = now.hour * 60 + now.minute + (1 if now.second else 0)
    if as_of:                                   # a replay of a past morning (testing only)
        now_min = int(as_of[:2]) * 60 + int(as_of[3:])
    picks = {"date": today, "published_min": now_min, "published_utc": datetime.datetime.utcnow().isoformat(timespec="seconds"),
             "rule": "Stocks in Play ORB, 15-min range, stop 25% of ATR, buying only, Rs 10,000 account",
             "charts": len(charts), "failed": len(failed)}
    if late and now_min > LATEST_PUBLISH:
        picks["note"] = "late start at %s IST, run on request" % hhmm(now_min)
    if now_min > LATEST_PUBLISH and not late:
        picks.update(picks=[], note="missed: the job only ran at %s IST" % hhmm(now_min))
    else:
        picks["picks"] = describe(choose(charts, today, names, sp), names, now_min, sp, today)
    picks["live"] = live_order(picks)
    text = alert_text(picks) if picks.get("picks") or not picks.get("note") else picks["note"]
    if late and picks.get("note"):
        text = "LATE START %s\n%s" % (hhmm(now_min), text)
    picks["alert"] = text
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(picks, fh, indent=1)
    write_outputs(load_trades())
    print(text)
    notify(text)
    return 0


# ---------------------------------------------------------------- ledger, summary and the sheet

def load_trades():
    p = os.path.join(OUT, "trades.csv")
    if not os.path.exists(p):
        return []
    with open(p, newline="") as fh:
        return list(csv.DictReader(fh))


def save_trades(rows):
    rows = sorted(rows, key=lambda r: (r["date"], r["symbol"]))
    with open(os.path.join(OUT, "trades.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, FIELDS)
        w.writeheader()
        w.writerows(rows)


def settle_mode(fetch=fetch_minutes):
    rows = load_trades()
    done = {r["date"] for r in rows}
    now = ist_now()
    pdir = os.path.join(OUT, "picks")
    for f in sorted(os.listdir(pdir)) if os.path.isdir(pdir) else []:
        day = f[:-5]
        if day in done or (day == now.strftime("%Y-%m-%d") and now.hour * 60 + now.minute < 15 * 60 + 35):
            continue
        with open(os.path.join(pdir, f)) as fh:
            picks = json.load(fh)
        try:
            new = settle_day(picks, fetch)
        except Exception as e:  # noqa: BLE001
            print("could not settle %s: %s" % (day, e))
            continue
        rows += new
        print("settled %s: %s" % (day, ", ".join("%s %s %s" % (r["symbol"], r["outcome"] or r["status"], r["net"]) for r in new)))
    save_trades(rows)
    return rows


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def summarise(rows):
    days = sorted({r["date"] for r in rows})
    filled = [r for r in rows if num(r["net"]) is not None]
    nets = [num(r["net"]) for r in filled]
    daily = {d: sum(num(r["net"]) for r in filled if r["date"] == d) for d in days}
    run = peak = dd = 0.0
    for d in days:
        run += daily[d]
        peak = max(peak, run)
        dd = min(dd, run - peak)
    orders = [r for r in rows if r["status"] == "order"]
    slips = [num(r["entry_slip_pct"]) for r in filled if num(r["entry_slip_pct"]) is not None]
    ideal = sum(num(r["ideal_net"]) or 0 for r in orders)
    return {"sessions": len(days), "orders": len(orders), "filled": len(filled),
            "not_triggered": sum(1 for r in orders if r["outcome"] == "not triggered"),
            "skipped_late": sum(1 for r in rows if "already broke out" in r["status"]),
            "missed_days": sum(1 for r in rows if r["status"].startswith("missed")),
            "wins": sum(1 for x in nets if x > 0), "net": round(sum(nets), 2), "ideal_net": round(ideal, 2),
            "charges": round(sum(num(r["charges"]) or 0 for r in filled), 2),
            "account": round(CAPITAL + sum(nets), 2), "max_drawdown": round(dd, 2),
            "avg_entry_slip_pct": round(sum(slips) / len(slips), 3) if slips else None,
            "daily": [[d, round(daily[d], 2)] for d in days]}


def sheet_rows(rows, s):
    def money(x):
        return round(x, 2) if x is not None else ""
    out = [["India paper test: Stocks in Play ORB, stop 25% of ATR, buying only, Rs 10,000 account"],
           ["Paper only: no orders are placed. Prices after the alert time only, fills 0.05% worse, Zerodha charges."],
           [],
           ["Sessions", "Orders", "Filled", "Wins", "Net after charges ₹", "Account ₹", "Charges ₹",
            "Ideal (no delay) ₹", "Avg entry slippage %", "Broke out before alert", "Days missed", "Max drawdown ₹"],
           [s["sessions"], s["orders"], s["filled"], s["wins"], s["net"], s["account"], s["charges"], s["ideal_net"],
            s["avg_entry_slip_pct"] if s["avg_entry_slip_pct"] is not None else "", s["skipped_late"], s["missed_days"],
            s["max_drawdown"]],
           [],
           ["Date", "Alert (IST)", "Stock", "Company", "Rel. volume", "Status", "Buy trigger ₹", "Limit ₹", "Stop ₹",
            "Qty", "Entry ₹", "Entry time", "Exit ₹", "Exit time", "Outcome", "Entry slippage %", "Charges ₹",
            "Net P&L ₹", "No-delay outcome", "No-delay net ₹"]]
    for r in sorted(sorted(rows, key=lambda r: r["symbol"]), key=lambda r: r["date"], reverse=True):
        out.append(["'" + r["date"], r["published"], r["symbol"], r["name"], num(r["rel_vol"]) or "", r["status"],
                    money(num(r["trigger"])), money(num(r["limit"])), money(num(r["stop"])),
                    int(num(r["qty"])) if num(r["qty"]) else "", money(num(r["entry"])), r["entry_time"],
                    money(num(r["exit"])), r["exit_time"], r["outcome"], money(num(r["entry_slip_pct"])),
                    money(num(r["charges"])), money(num(r["net"])), r["ideal_outcome"], money(num(r["ideal_net"]))])
    return out


def pending_rows(rows):
    """Published orders not settled yet, so the sheet shows the day's orders as soon as they are out."""
    done = {r["date"] for r in rows}
    out = []
    pdir = os.path.join(OUT, "picks")
    for f in sorted(os.listdir(pdir)) if os.path.isdir(pdir) else []:
        if f[:-5] in done:
            continue
        with open(os.path.join(pdir, f)) as fh:
            picks = json.load(fh)
        pub = picks.get("published_min")
        for p in picks.get("picks", []) or [{"symbol": "", "status": picks.get("note") or "no stocks qualified"}]:
            row = {k: "" for k in FIELDS}
            row.update(date=picks["date"], symbol=p["symbol"], name=p.get("name", ""), rel_vol=p.get("rel_vol", ""),
                       published=hhmm(pub) if pub else "", trigger=p.get("trigger", ""), limit=p.get("limit", ""),
                       stop=p.get("stop", ""), qty=p.get("qty", ""),
                       status="order: results after the close" if p["status"] == "order" else p["status"])
            out.append(row)
    return out


def write_outputs(rows):
    s = summarise(rows)
    rows = rows + pending_rows(rows)
    with open(os.path.join(OUT, "summary.json"), "w") as fh:
        json.dump(s, fh, indent=1)
    with open(os.path.join(OUT, "sheet_paper.json"), "w") as fh:
        json.dump(sheet_rows(rows, s), fh, ensure_ascii=False)
    print(json.dumps({k: v for k, v in s.items() if k != "daily"}))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("prep", "picks", "settle", "sheet"))
    ap.add_argument("--repo", default="day-trader-skill")
    ap.add_argument("--date", help="India date (default: today in India)")
    ap.add_argument("--late", action="store_true", help="picks only: publish even after 10:30 (a run on request)")
    ap.add_argument("--as-of", help="picks only: replay a past morning as if published at HH:MM India time")
    a = ap.parse_args()
    today = a.date or ist_now().strftime("%Y-%m-%d")
    os.makedirs(OUT, exist_ok=True)
    if a.mode == "prep":
        prep(a.repo, today)
    elif a.mode == "picks":
        picks_mode(a.repo, today, a.as_of, a.late)
    elif a.mode == "settle":
        write_outputs(settle_mode())
    else:
        write_outputs(load_trades())
    return 0


if __name__ == "__main__":
    sys.exit(main())
