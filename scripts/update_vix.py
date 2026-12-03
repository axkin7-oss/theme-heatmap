"""VIX·SPY 매수 타이밍 페이지 데이터: data/vix.json 을 만든다.

GitHub Actions 에서 아침 묶음 실행(morning.yml)과 예비 예약(update-vix.yml)으로 돈다. API 키는 필요 없다.

출처: Yahoo Finance 일봉(yfinance)
- SPY : 종가와 배당금으로 직접 계산한 배당 재투자 가격(야후 수정종가와 같은 공식)
- ^VIX: 종가
- ^IRX: 13주 국채 금리(%). 현금으로 기다리는 동안 받는 이자로 쓴다.

계산은 claude.ai 'VIX와 SPY 매수 타이밍' 분석(2026-11-18, analysis.js)을 그대로 옮겼다.
- SPY 거래일에 맞춰 줄을 세우고, VIX·금리가 빈 날은 바로 앞 값을 쓴다.
- 신호는 그날 VIX 종가, 매수는 다음 거래일 SPY 종가. 1년=252, 3년=756, 5년=1260거래일.
- 반올림은 자바스크립트 Math.round 와 같게(0.5 는 올림) 해서 원래 숫자와 맞춘다.
원래 분석은 '최근 10년'과 비교 기간 시작을 2016-11-17·2006-11-17 로 고정했지만,
여기서는 마지막 날짜에서 10년·20년 전으로 매일 함께 움직인다.

원래 숫자와 맞춰 보기:
    python scripts/update_vix.py --until 2026-11-17 --out 다른곳.json
"""
import argparse
import json
import math
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "vix.json"
START = "1993-01-01"
Y1, Y3, Y5 = 252, 756, 1260
BUCKETS = [("<15", 0, 15), ("15-20", 15, 20), ("20-25", 20, 25),
           ("25-30", 25, 30), ("30-40", 30, 40), ("40+", 40, 999)]
EVENT_THRESHOLDS = [20, 25, 30, 35, 40, 50]
WAIT_THRESHOLDS = [20, 25, 30, 40]
FIRST_SAVING_DAY = "1993-02-01"   # 매달 100달러 모으기의 첫 달 (SPY 가 생긴 다음 달)
RECENT_DAYS = 260                 # '지금' 차트에 쓰는 최근 일봉 수 (약 1년)
MIN_DAYS = 8000                   # 이보다 짧으면 받다 만 것으로 보고 파일을 바꾸지 않는다


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ 숫자 도우미 (analysis.js 와 같게)

def js_round(x):
    """자바스크립트 Math.round: 0.5 는 위로 올린다."""
    return math.floor(x + 0.5)


def pct(x):
    """비율 → 퍼센트, 소수 첫째 자리 (analysis.js 의 r)."""
    if x is None or not math.isfinite(x):
        return None
    return js_round(x * 1000) / 10


def rnd(x, digits):
    if x is None or not math.isfinite(x):
        return None
    k = 10 ** digits
    return js_round(x * k) / k


def med(a):
    if not a:
        return None
    s = sorted(a)
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def mean(a):
    return sum(a) / len(a) if a else None


def share(a, cond):
    return sum(1 for x in a if cond(x)) / len(a) if a else None


def lowest(a):
    return min(a) if a else None


def highest(a):
    return max(a) if a else None


def bucket_of(v):
    for name, lo, hi in BUCKETS:
        if lo <= v < hi:
            return name
    return None


def years_before(d, n):
    try:
        return d.replace(year=d.year - n)
    except ValueError:          # 2월 29일
        return d.replace(year=d.year - n, day=28)


# ------------------------------------------------------------------ 받기

def daily(symbol, columns):
    """{열: {'YYYY-MM-DD': 값}} (미국 동부 날짜). 잠깐 막히는 경우가 있어 세 번까지 시도한다."""
    last = None
    for i in range(3):
        try:
            df = yf.download(symbol, start=START, interval="1d", auto_adjust=False, actions=True,
                             progress=False, ignore_tz=False, multi_level_index=False, timeout=30)
            if df is None or df.empty or "Close" not in df:
                raise RuntimeError("빈 응답")
            idx = pd.DatetimeIndex(df.index)
            if idx.tz is not None:
                idx = idx.tz_convert("America/New_York").tz_localize(None)
            keys = [d.strftime("%Y-%m-%d") for d in idx]
            out = {}
            for col in columns:
                s = df[col] if col in df else pd.Series(0.0, index=df.index)
                if isinstance(s, pd.DataFrame):
                    s = s.iloc[:, 0]
                out[col] = {k: float(v) for k, v in zip(keys, s.values) if pd.notna(v)}
            closes = out["Close"]
            log(f"{symbol}: {len(closes)} rows, {min(closes)} .. {max(closes)}")
            return out
        except Exception as e:
            last = e
            log(f"{symbol}: 시도 {i + 1} 실패 ({type(e).__name__})")
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"{symbol} 받기 실패: {last}")


def total_return(close, dividends):
    """배당 재투자 가격(야후 수정종가와 같은 공식). 배당락일 하루 전까지의 가격에 (1 - 배당 / 전날 종가)를 곱해 간다.
    야후가 주는 수정종가는 받을 때마다 소수점 끝자리가 흔들려서, 흔들리지 않는 종가·배당으로 직접 계산한다."""
    days = sorted(close)
    adj, factor = {}, 1.0
    for i in range(len(days) - 1, -1, -1):
        d = days[i]
        adj[d] = close[d] * factor
        div = dividends.get(d, 0.0)
        if div and i > 0:
            factor *= 1 - div / close[days[i - 1]]
    return adj


def align(spy, vix, irx, until=None):
    """SPY 거래일 기준으로 줄 세우기. VIX·금리가 빈 날은 바로 앞 값 (금리 첫 값이 없으면 3%)."""
    dates, adj, vx, ir = [], [], [], []
    lv, li = None, 3.0
    for d in sorted(spy):
        if until and d > until:
            break
        if d in vix:
            lv = vix[d]
        if d in irx:
            li = irx[d]
        if lv is None:          # VIX 가 아직 없는 첫날들은 건너뛴다 (실제로는 생기지 않음)
            continue
        dates.append(d)
        adj.append(spy[d])
        vx.append(lv)
        ir.append(li)
    return dates, adj, vx, ir


# ------------------------------------------------------------------ 계산

def bucket_stats(adj, vix, start_idx):
    """그날 VIX 종가 구간별로, 다음 날 종가에 산 경우의 1·3·5년 성과."""
    n = len(adj)
    out = {}

    def run(name, lo, hi):
        f1, f3, f5, dd = [], [], [], []
        days = clusters = 0
        last_day = -999
        for t in range(start_idx, n - 1):
            if not (lo <= vix[t] < hi):
                continue
            days += 1
            if t - last_day > 20:     # 20거래일 넘게 떨어져 있으면 다른 구간으로 센다
                clusters += 1
            last_day = t
            b = t + 1
            p = adj[b]
            if b + Y1 < n:
                f1.append(adj[b + Y1] / p - 1)
                dd.append(min(adj[b + 1:b + Y1 + 1]) / p - 1)
            if b + Y3 < n:
                f3.append((adj[b + Y3] / p) ** (1 / 3) - 1)
            if b + Y5 < n:
                f5.append((adj[b + Y5] / p) ** (1 / 5) - 1)
        out[name] = {
            "days": days, "episodes": clusters,
            "n1": len(f1), "med1": pct(med(f1)), "avg1": pct(mean(f1)), "pos1": pct(share(f1, lambda x: x > 0)),
            "worst1": pct(lowest(f1)), "best1": pct(highest(f1)),
            "medDD": pct(med(dd)), "worstDD": pct(lowest(dd)),
            "n3": len(f3), "med3ann": pct(med(f3)), "pos3": pct(share(f3, lambda x: x > 0)),
            "n5": len(f5), "med5ann": pct(med(f5)), "pos5": pct(share(f5, lambda x: x > 0)), "worst5ann": pct(lowest(f5)),
        }

    run("ALL", 0, 999)
    for name, lo, hi in BUCKETS:
        run(name, lo, hi)
    return out


def bucket_rows(stats, period, label):
    rows = []
    for name in [b[0] for b in BUCKETS] + ["ALL"]:
        s = dict(stats[name])
        if name == "ALL":
            s["episodes"] = None
        rows.append({"key": f"{period}|{name}", "period": period, "period_label": label, "bucket": name, **s})
    return rows


def spike_events(dates, adj, vix):
    """60거래일 넘게 X 아래에 있다가 처음 X 이상으로 마감한 날. 다음 거래일 종가에 산다."""
    n = len(adj)
    out = []
    for x in EVENT_THRESHOLDS:
        below = 999
        for t in range(n - 1):
            if vix[t] >= x:
                if below >= 60:
                    b = t + 1
                    p = adj[b]
                    e = {"key": f"{x}|{dates[t]}", "threshold": x, "date": dates[t], "vix": rnd(vix[t], 1),
                         "peak_vix": rnd(max(vix[t:min(n, t + 60)]), 1),
                         "r1": None, "dd": None, "bottom": None, "dd_so_far": None, "to_date": None}
                    if b + Y1 < n:
                        window = adj[b + 1:b + Y1 + 1]
                        low = min(window)
                        e["r1"] = pct(adj[b + Y1] / p - 1)
                        e["dd"] = pct(low / p - 1)
                        e["bottom"] = dates[b + 1 + window.index(low)]
                    else:              # 아직 1년이 안 지난 사건: 지금까지의 성과
                        rest = adj[b + 1:]
                        e["dd_so_far"] = pct(min(rest) / p - 1) if rest else None
                        e["to_date"] = pct(adj[-1] / p - 1)
                    e["r3ann"] = pct((adj[b + Y3] / p) ** (1 / 3) - 1) if b + Y3 < n else None
                    e["r5ann"] = pct((adj[b + Y5] / p) ** (1 / 5) - 1) if b + Y5 < n else None
                    out.append(e)
                below = 0
            else:
                below += 1
    return out


def event_summary(events):
    """기준별 요약. 원래 분석처럼 사건마다 반올림한 값으로 중앙값을 내고, 플러스 비율은 정수 퍼센트로 쓴다."""
    rows = []
    for x in EVENT_THRESHOLDS:
        ev = [e for e in events if e["threshold"] == x]
        col = lambda k: [e[k] for e in ev if e[k] is not None]
        r1s, dds = col("r1"), col("dd")
        pos = share(r1s, lambda v: v > 0)
        rows.append({"threshold": x, "events": len(ev), "n1": len(r1s),
                     "med1": rnd(med(r1s), 2), "pos1": rnd(pos * 100, 0) if pos is not None else None,
                     "medDD": rnd(med(dds), 2), "worstDD": lowest(dds), "worst1": lowest(r1s),
                     "med3ann": rnd(med(col("r3ann")), 2), "med5ann": rnd(med(col("r5ann")), 2)})
    return rows


def simulate(dates, adj, vix, irx, start_date, x=None, deadline_months=None):
    """매달 첫 거래일에 100달러. x 가 없으면 바로 산다. 있으면 현금(13주 국채 이자)으로 들고 있다가
    VIX 종가가 x 이상인 다음 거래일 종가에 모두 산다. deadline_months 가 있으면 그만큼 기다린 돈은 그냥 산다."""
    n = len(adj)
    i0 = next(i for i, d in enumerate(dates) if d >= start_date)
    shares, contributed, queue = 0.0, 0, []   # queue: [금액, 마감 인덱스]
    last_month, last_deploy, max_wait, pending = None, i0, 0, False
    for t in range(i0, n):
        dr = (irx[t] or 0) / 100 / 252
        for q in queue:
            q[0] *= (1 + dr)
        if pending and queue:
            shares += sum(q[0] for q in queue) / adj[t]
            queue = []
            max_wait = max(max_wait, t - last_deploy)
            last_deploy = t
        pending = False
        if deadline_months is not None and queue:
            due = [q for q in queue if q[1] <= t]
            if due:
                shares += sum(q[0] for q in due) / adj[t]
                queue = [q for q in queue if q[1] > t]
        m = dates[t][:7]
        if m != last_month:
            last_month = m
            contributed += 100
            if x is None:
                shares += 100 / adj[t]
            else:
                dl = t + js_round(deadline_months * 21) if deadline_months is not None else math.inf
                queue.append([100.0, dl])
        if x is not None and vix[t] >= x:
            pending = True
    cash = sum(q[0] for q in queue)
    max_wait = max(max_wait, n - 1 - last_deploy)
    return {"contributed": contributed, "value": js_round(shares * adj[-1] + cash),
            "cash_left": js_round(cash), "max_wait_months": js_round(max_wait / 21)}


def wait_rows(dates, adj, vix, irx, periods):
    rows = []
    for start, label in periods:
        base = simulate(dates, adj, vix, irx, start)
        common = {"start": start, "period_label": label, "contributed": base["contributed"]}
        rows.append({"key": f"{start}|DCA", **common, "strategy": "DCA", "rule": "매달 바로 매수", "threshold": None,
                     "deadline_6m": False, "value": base["value"], "vs_dca_pct": 0.0, "cash_left": 0, "max_wait_months": None})
        for x in WAIT_THRESHOLDS:
            for six in (False, True):
                s = simulate(dates, adj, vix, irx, start, x, 6 if six else None)
                name = f"wait{x}" + ("_max6m" if six else "")
                rows.append({"key": f"{start}|{name}", **common, "strategy": name,
                             "rule": f"VIX {x} 이상까지 대기" + (", 최대 6개월" if six else ""),
                             "threshold": x, "deadline_6m": six, "value": s["value"],
                             "vs_dca_pct": js_round(1000 * (s["value"] / base["value"] - 1)) / 10,
                             "cash_left": s["cash_left"], "max_wait_months": None if six else s["max_wait_months"]})
    return rows


def monthly_rows(dates, adj, vix):
    """월말 SPY 수정종가, 그 달 VIX 종가 최고값, 월말 VIX 종가."""
    months = {}
    for d, a, v in zip(dates, adj, vix):
        m = months.setdefault(d[:7], {"spy": a, "max": v, "close": v})
        m["spy"], m["close"], m["max"] = a, v, max(m["max"], v)
    return [{"month": k, "spy_tr": rnd(m["spy"], 2), "vix_max": rnd(m["max"], 1), "vix_close": rnd(m["close"], 1)}
            for k, m in sorted(months.items())]


def now_block(dates, adj, vix):
    """오늘(마지막 거래일) 상태: VIX 구간, 기준선 아래에 머문 날 수, 오늘 새로 생긴 급등 사건."""
    n = len(vix)
    below, last_above, new_events = {}, {}, []
    for x in EVENT_THRESHOLDS:
        k = 0
        while k < n and vix[n - 1 - k] < x:
            k += 1
        below[str(x)] = k                      # 0 이면 오늘 x 이상
        idx = n - 1 - k
        last_above[str(x)] = dates[idx] if idx >= 0 else None
        if k == 0:                             # 오늘 x 이상: 그 전에 60거래일 넘게 아래였으면 새 사건
            j = 0
            while n - 2 - j >= 0 and vix[n - 2 - j] < x:
                j += 1
            if j >= 60:
                new_events.append(x)
    return {"date": dates[-1], "vix": rnd(vix[-1], 2), "vix_prev": rnd(vix[-2], 2), "prev_date": dates[-2],
            "bucket": bucket_of(vix[-1]), "spy": rnd(adj[-1], 2),
            "below": below, "last_above": last_above, "new_events": new_events}


def build(dates, adj, vix, irx):
    end = date.fromisoformat(dates[-1])
    first = date.fromisoformat(dates[0])
    r10 = years_before(end, 10).isoformat()
    r20 = years_before(end, 20).isoformat()

    def span_label(start_iso):
        s = date.fromisoformat(start_iso)
        years = end.year - s.year - (1 if (end.month, end.day) < (s.month, s.day) else 0)
        return f"{s.year}.{s.month}~ ({years}년)"

    r10d = date.fromisoformat(r10)
    full_label = f"{first.year}~{end.year} 전체"
    recent_label = f"최근 10년({r10d.year}.{r10d.month}~)"
    start10 = next(i for i, d in enumerate(dates) if d >= r10)
    events = spike_events(dates, adj, vix)
    periods = [(FIRST_SAVING_DAY, span_label(FIRST_SAVING_DAY)), (r20, span_label(r20)), (r10, span_label(r10))]
    return {
        "v": 1,
        "asOf": dates[-1],
        "range": {"start": dates[0], "end": dates[-1], "days": len(dates)},
        "labels": {"full": full_label, "recent10": recent_label, "recent10Start": r10},
        "now": now_block(dates, adj, vix),
        "recent": [[dates[i], rnd(vix[i], 2), rnd(adj[i], 2)] for i in range(max(0, len(dates) - RECENT_DAYS), len(dates))],
        "monthly": monthly_rows(dates, adj, vix),
        "buckets": bucket_rows(bucket_stats(adj, vix, 0), "full", full_label)
                   + bucket_rows(bucket_stats(adj, vix, start10), "recent10", recent_label),
        "eventSummary": event_summary(events),
        "events": events,
        "waitVsDca": wait_rows(dates, adj, vix, irx, periods),
    }


def write_if_changed(path, payload):
    """값이 그대로면 파일을 건드리지 않는다 (시각만 바뀐 커밋을 만들지 않으려고)."""
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            old.pop("generatedAt", None)
            if old == payload:
                return False
        except Exception:
            pass
    out = {**payload, "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--until", default=None, help="이 날짜(YYYY-MM-DD)까지만 써서 계산 (원래 분석과 맞춰 볼 때)")
    args = ap.parse_args()

    spy = daily("SPY", ["Close", "Dividends"])
    vix = daily("^VIX", ["Close"])["Close"]
    irx = daily("^IRX", ["Close"])["Close"]
    dates, adj, vx, ir = align(total_return(spy["Close"], spy["Dividends"]), vix, irx, args.until)
    if len(dates) < MIN_DAYS:
        log(f"거래일이 {len(dates)}일뿐이라 받다 만 것 같아요. 파일을 바꾸지 않아요.")
        sys.exit(1)
    age = (datetime.now(timezone.utc).date() - date.fromisoformat(dates[-1])).days
    if age > 7 and not args.until:
        log(f"주의: 마지막 거래일이 {dates[-1]}로 {age}일 전이에요.")

    payload = build(dates, adj, vx, ir)
    changed = write_if_changed(Path(args.out), payload)
    log(f"{'wrote' if changed else 'unchanged'}: {len(dates)} days, {dates[0]} .. {dates[-1]}, "
        f"{len(payload['events'])} events, {len(payload['monthly'])} months")


if __name__ == "__main__":
    main()
