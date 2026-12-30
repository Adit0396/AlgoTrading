#!/usr/bin/env python3
"""Multi-market strategy race, net of trading costs. Simulation only: no orders anywhere.

Every weekday the same five index-ETF strategies run on the main index ETF of seven stock markets,
each with the same A$10,000-sized account and that market's estimated broker costs and spread
taken off every trade. Results are kept per day (Yahoo only serves 60 days of 5-minute bars), so
the board shows a 60-day backtest and a forward race from FORWARD_FROM.

Strategies (the same code as research.py's race, from strategies.py, plus two simple ones):
  orb      15-minute opening-range breakout on the ETF: first 5-minute close above the range high
           buys, below the low sells short; stop at the other side of the range; flat at the close.
  vwap     VWAP trend (Zarattini & Aziz 2023): long above the session VWAP, short below.
  momentum Intraday momentum (Gao, Han, Li & Zhou 2018): the last half hour in the direction of the
           move from yesterday's close to 30 minutes after the open.
  noise    Noise-area momentum (Zarattini, Aziz & Barbon 2024): breakouts from the usual intraday
           range, checked every 30 minutes.
  hold     Buy and hold the ETF (close to close, no trading costs): the benchmark.

Costs (estimates, per round trip, as a share of the position):
  India: Zerodha's intraday charges (live_check.charges) on about Rs 6 lakh, plus 3 bps spread.
  Others: IBKR fixed-rate commission for an A$10,000-sized position (both sides) plus 2-3 bps spread.
Shorting the ETF intraday needs a margin account; the strategies that short assume one.

Usage: python3 global_race.py [--out global-race-data] [--offline DIR]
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
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import strategies as st  # noqa: E402

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
FORWARD_FROM = "2026-12-31"
FORWARD_DAYS = 30
ACCOUNT = 1_000_000.0          # big enough that share rounding doesn't matter; results are in % of the account
AUD = 10_000                   # the board also shows A$ on an A$10,000 account (FX moves ignored)

# key, label, Yahoo symbol, ETF name, exchange time zone, open (h, m), close (h, m), cost per round trip (bps)
MARKETS = [
    ("us", "US", "SPY", "SPDR S&P 500 ETF", "America/New_York", (9, 30), (16, 0), 5.0),
    ("in", "India", "NIFTYBEES.NS", "Nippon India Nifty 50 BeES", "Asia/Kolkata", (9, 15), (15, 30), None),
    ("au", "Australia", "STW.AX", "SPDR S&P/ASX 200 ETF", "Australia/Sydney", (10, 10), (16, 0), 19.0),
    ("uk", "UK", "ISF.L", "iShares Core FTSE 100 ETF", "Europe/London", (8, 0), (16, 30), 14.0),
    ("de", "Germany", ("EXS1.DE", "DBXD.DE", "^GDAXI"), "DAX ETF (iShares Core DAX, Xtrackers DAX or the index)",
     "Europe/Berlin", (9, 0), (17, 30), 12.0),
    ("jp", "Japan", "1321.T", "Nikkei 225 ETF (Nomura)", "Asia/Tokyo", (9, 0), (15, 30), 18.0),
    ("hk", "Hong Kong", "2800.HK", "Tracker Fund of Hong Kong", "Asia/Hong_Kong", (9, 30), (16, 0), 19.0),
]
STRATS = [
    ("orb", "Opening-range breakout", "15-min range on the ETF, long or short, stop at the other side"),
    ("vwap", "VWAP trend", "long above VWAP, short below, all day"),
    ("momentum", "Intraday momentum", "last half hour in the direction of the first half hour"),
    ("noise", "Noise-area momentum", "breakouts from the usual intraday range, every 30 min"),
    ("hold", "Buy and hold", "own the ETF (benchmark, no costs)"),
]
FIELDS = ["date", "market", "strategy", "trades", "gross_pct", "cost_pct", "net_pct", "detail"]

# Stock strategies already raced each day by research.py (no costs there). Their P&L is turned into % of
# that race's account and each trade is charged a round trip on a third of the leveraged account (the
# largest position those races take). key, label, race file, account, max position, cost per trade
STOCK_RACES = [
    ("us_stocks", "US stocks", "forward-test-data/review/race.csv", 5000.0, 5000.0 * 4 / 3, None),
    ("in_stocks", "India stocks", "forward-test-data-india/review/race.csv", 500000.0, 500000.0 * 5 / 3, None),
]
STOCK_STRATS = [
    ("v2", "15-min ORB, top 3 by money traded", "the ORB rule the forward test has traded since October"),
    ("sip", "Stocks in Play ORB", "top 3 stocks by relative volume, stop 10% of ATR, long or short"),
]


def india_bps():
    from live_check import charges
    v = 600_000
    return charges(v, v) / v * 1e4 + 3.0


def stock_trade_cost_pct(key, account, position):
    """One round trip on `position`, as % of the account: Zerodha charges + 5 bps spread in India,
    IBKR fixed $0.005 a share (min $1) + 3 bps spread in the US (a $60 share assumed)."""
    if key == "in_stocks":
        from live_check import charges
        return (charges(position, position) + position * 5e-4) / account * 100
    shares = position / 60.0
    return (2 * max(1.0, 0.005 * shares) + position * 3e-4) / account * 100


def stock_rows(rows, here=HERE):
    have = {(r["date"], r["market"]) for r in rows}
    status = {}
    for key, label, rel, account, position, _ in STOCK_RACES:
        path = os.path.join(here, rel)
        if not os.path.exists(path):
            status[key] = "no race file"
            continue
        per = stock_trade_cost_pct(key, account, position)
        new = 0
        with open(path, newline="") as fh:
            for r in csv.DictReader(fh):
                if r["strategy"] not in dict((k, 1) for k, _, _ in STOCK_STRATS) or (r["date"], key) in have:
                    continue
                n = int(r["trades"])
                g = float(r["pnl"]) / account * 100
                rows.append({"date": r["date"], "market": key, "strategy": r["strategy"], "trades": n,
                             "gross_pct": round(g, 4), "cost_pct": round(n * per, 4),
                             "net_pct": round(g - n * per, 4), "detail": r["detail"][:120]})
                new += 1
        status[key] = "from %s, %.2f%% of the account per trade in costs, %d new rows" % (rel, per, new)
    return rows, status


def cost_bps(m):
    return india_bps() if m[7] is None else m[7]


# ---------------------------------------------------------------- data

def fetch(sym):
    last = None
    for host in ("query2", "query1"):
        url = "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=60d&interval=5m" % (host, urllib.parse.quote(sym))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3)
    raise RuntimeError("no chart for %s: %s" % (sym, last))


def sessions(text, tz, open_hm, close_hm):
    """Yahoo chart JSON -> {date: {i: bar}} with i the 5-minute bar number from the open, counting only
    trading bars (so a lunch break doesn't leave a gap). Missing bars are filled with the previous close
    (zero volume); a day missing more than 10% of its bars is dropped, and so is today's unfinished one."""
    res = json.loads(text)["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    zone = ZoneInfo(tz)
    o0, c0 = open_hm[0] * 60 + open_hm[1], close_hm[0] * 60 + close_hm[1]
    raw = {}
    for i, ts in enumerate(res.get("timestamp") or []):
        t = datetime.datetime.fromtimestamp(ts, zone)
        m = t.hour * 60 + t.minute
        if not o0 <= m < c0:
            continue
        o, h, l, c, v = (q[k][i] for k in ("open", "high", "low", "close", "volume"))
        if None in (o, h, l, c):
            continue
        raw.setdefault(t.strftime("%Y-%m-%d"), {})[m] = {"o": o, "h": h, "l": l, "c": c, "v": v or 0}
    if not raw:
        return {}
    if not any(b["v"] for d in raw.values() for b in d.values()):   # an index has no volume: weight bars equally
        for d in raw.values():
            for b_ in d.values():
                b_["v"] = 1
    slots = sorted({m for d in raw.values() for m in d})
    # the usual session: minutes seen on at least half the days (drops odd auction bars, keeps lunch gaps out)
    count = {m: sum(1 for d in raw.values() if m in d) for m in slots}
    usual = [m for m in slots if count[m] >= len(raw) / 2]
    today = datetime.datetime.now(zone).strftime("%Y-%m-%d")
    out = {}
    for day, bars in sorted(raw.items()):
        have = [m for m in usual if m in bars]
        if len(have) < 0.9 * len(usual) or usual[0] not in bars:
            continue
        if day == today and datetime.datetime.now(zone).hour * 60 + datetime.datetime.now(zone).minute < c0 + 15:
            continue
        D, prev = {}, None
        for i, m in enumerate(usual):
            b = bars.get(m) or {"o": prev["c"], "h": prev["c"], "l": prev["c"], "c": prev["c"], "v": 0}
            D[i] = b
            prev = b
        out[day] = D
    return out


# ---------------------------------------------------------------- strategies

def orb(D, last, range_bars=3):
    hi = max(D[i]["h"] for i in range(range_bars))
    lo = min(D[i]["l"] for i in range(range_bars))
    pos = entry = None
    for i in range(range_bars, last + 1):
        b = D[i]
        if pos is None:
            if i == last:
                return []
            if b["c"] > hi:
                pos, entry = 1, b["c"]
            elif b["c"] < lo:
                pos, entry = -1, b["c"]
            continue
        stop = lo if pos > 0 else hi
        if (pos > 0 and b["l"] <= stop) or (pos < 0 and b["h"] >= stop):
            px = min(stop, b["o"]) if pos > 0 else max(stop, b["o"])
            return [{"side": pos, "entry": entry, "exit": px, "why": "stop"}]
        if i == last:
            return [{"side": pos, "entry": entry, "exit": b["c"], "why": "close"}]
    return []


def pct(trades):
    """Trades with entry, exit, side -> gross % of a whole-account position each."""
    return sum(t["side"] * (t["exit"] / t["entry"] - 1) * 100 for t in trades)


def as_simple(ts):
    return [{"side": 1 if t["side"] == "long" else -1, "entry": t["entry"], "exit": t["exit"]} for t in ts
            if t.get("entry")]


def day_results(m, days, iso):
    """{strategy: (trades, gross %, detail)} for one market and session."""
    D = days[iso]
    last = max(D)
    out = {}
    t = orb(D, last)
    out["orb"] = (len(t), pct(t), ", ".join("%s %s" % ("long" if x["side"] > 0 else "short", x["why"]) for x in t)
                  or "no breakout")
    ts = st.vwap_trend(m[1], D, last, ACCOUNT, 0)
    if ts is not None:
        out["vwap"] = (len(ts), pct(as_simple(ts)), "%d flips" % len(ts))
    prev = sorted(d for d in days if d < iso)
    pc = days[prev[-1]][max(days[prev[-1]])]["c"] if prev else None
    ts = st.intraday_momentum(m[1], D, pc, 5, last - 6, last, ACCOUNT, 0)
    if ts is not None:
        out["momentum"] = (len(ts), pct(as_simple(ts)), ", ".join("%s" % x["side"] for x in ts) or "no signal")
    ts = st.noise_area(m[1], days, iso, last, ACCOUNT, 0)
    if ts is not None:
        out["noise"] = (len(ts), pct(as_simple(ts)), ", ".join("%s %s" % (x["side"], x["outcome"]) for x in ts)
                        or "stayed inside")
    if pc:
        out["hold"] = (0, (D[last]["c"] / pc - 1) * 100, "close to close")
    return out


# ---------------------------------------------------------------- ledger and board

def load(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def update(rows, fetch_fn=fetch):
    have = {(r["date"], r["market"]) for r in rows}
    status = {}
    for m in MARKETS:
        days, used, err = {}, None, None
        for sym in (m[2] if isinstance(m[2], tuple) else (m[2],)):
            try:
                days = sessions(fetch_fn(sym), m[4], m[5], m[6])
            except Exception as e:  # noqa: BLE001
                err = e
                continue
            print("  %s %s: %d sessions" % (m[1], sym, len(days)))
            if len(days) >= 20:
                used = sym
                break
        if not used:
            status[m[0]] = "data failed: %s" % (err or "too few full sessions")
            print(m[1], status[m[0]])
            continue
        bps = cost_bps(m)
        new = 0
        for iso in sorted(days):
            if (iso, m[0]) in have or len([d for d in days if d < iso]) < 14:
                continue
            for k, (n, g, detail) in day_results(m, days, iso).items():
                cost = 0.0 if k == "hold" else n * bps / 100
                rows.append({"date": iso, "market": m[0], "strategy": k, "trades": n, "gross_pct": round(g, 4),
                             "cost_pct": round(cost, 4), "net_pct": round(g - cost, 4), "detail": detail})
            new += 1
        status[m[0]] = "%s: %d sessions loaded, %d new" % (used, len(days), new)
        print(m[1], status[m[0]])
    return rows, status


def board(rows):
    out = []
    groups = [(m[0], m[1], STRATS) for m in MARKETS] + [(k, label, STOCK_STRATS) for k, label, *_ in STOCK_RACES]
    for mk, mlabel, strats in groups:
        m = (mk, mlabel)
        for k, name, how in strats:
            rs = [r for r in rows if r["market"] == m[0] and r["strategy"] == k]
            fwd = [r for r in rs if r["date"] >= FORWARD_FROM]
            fwd_days = sorted({r["date"] for r in fwd})[:FORWARD_DAYS]
            fwd = [r for r in fwd if r["date"] in fwd_days]
            back = [r for r in rs if r["date"] < FORWARD_FROM]
            f = lambda xs, key: sum(float(x[key]) for x in xs)  # noqa: E731
            out.append({"market": m[1], "key": m[0], "strategy": name, "skey": k, "how": how,
                        "fwd_days": len(fwd), "fwd_net": f(fwd, "net_pct"), "fwd_trades": int(f(fwd, "trades")),
                        "fwd_win_days": sum(1 for x in fwd if float(x["net_pct"]) > 0),
                        "back_days": len(back), "back_net": f(back, "net_pct"), "back_gross": f(back, "gross_pct"),
                        "back_cost": f(back, "cost_pct"), "back_trades": int(f(back, "trades")),
                        "back_win_days": sum(1 for x in back if float(x["net_pct"]) > 0),
                        "back_worst": min((float(x["net_pct"]) for x in back), default=0.0)})
    return out


def sheet_rows(b, status, today):
    started = any(x["fwd_days"] for x in b)
    key = "fwd_net" if started else "back_net"
    ranked = sorted(b, key=lambda x: -x[key])
    rows = [["Global strategy race: 5 index-ETF strategies in 7 markets, plus 2 stock strategies in the US and India, "
             "all net of trading costs. Simulation only, no orders."],
            ["Forward race: %d trading days from %s (each market counts its own sessions). Backtest: the earlier sessions "
             "Yahoo still has (about 45 for the ETFs; the stock strategies since August). A$ = result on an A$10,000 account, exchange-rate moves ignored. Updated %s."
             % (FORWARD_DAYS, FORWARD_FROM, today)],
            ["Costs per round trip: " + "; ".join("%s %.0f bps" % (m[1], cost_bps(m)) for m in MARKETS)
             + ". Buy and hold has no costs."],
            [],
            ["Rank", "Market", "Strategy", "How it trades", "Forward days", "Forward net %", "Forward A$", "Forward trades",
             "Forward winning days", "Backtest days", "Backtest net %", "Backtest A$", "Backtest before costs %",
             "Backtest costs %", "Backtest trades", "Backtest winning days", "Worst backtest day %"]]
    for i, x in enumerate(ranked, 1):
        rows.append([i, x["market"], x["strategy"], x["how"], x["fwd_days"], round(x["fwd_net"], 2),
                     round(x["fwd_net"] / 100 * AUD), x["fwd_trades"], x["fwd_win_days"], x["back_days"],
                     round(x["back_net"], 2), round(x["back_net"] / 100 * AUD), round(x["back_gross"], 2),
                     round(x["back_cost"], 2), x["back_trades"], x["back_win_days"], round(x["back_worst"], 2)])
    rows += [[], ["Data"]] + [[m[1], m[3], status.get(m[0], "")] for m in MARKETS]
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "global-race-data"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, "race.csv")
    rows, status = update(load(path))
    rows, st2 = stock_rows(rows)
    status.update(st2)
    rows.sort(key=lambda r: (r["date"], r["market"], r["strategy"]))
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, FIELDS)
        w.writeheader()
        w.writerows(rows)
    b = board(rows)
    today = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    with open(os.path.join(a.out, "board.json"), "w") as fh:
        json.dump({"updated": today, "status": status, "board": b}, fh, indent=1)
    with open(os.path.join(a.out, "sheet_global.json"), "w") as fh:
        json.dump(sheet_rows(b, status, today), fh, ensure_ascii=False)
    for x in sorted(b, key=lambda x: -x["back_net"])[:10]:
        print("%-10s %-24s back %6.2f%% (gross %6.2f, costs %5.2f, %d days)" % (
            x["market"], x["strategy"], x["back_net"], x["back_gross"], x["back_cost"], x["back_days"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
