"""메르 법칙 페이지 데이터 수집기: data/mer.enc.json 을 만든다(비밀번호로 암호화).

GitHub Actions 에서 평일 장 마감 뒤(16:50 KST)와 다음 날 아침(08:20 KST)에 돈다.
시장 숫자는 암호화한 파일에만 쓴다. 저장소와 실행 기록(로그)은 공개라서,
로그에는 건수와 날짜만 남기고 숫자는 찍지 않는다.

출처
- VKOSPI: KRX Open API '파생상품지수 시세정보'(Secret KRX_API_KEY 가 있을 때, 전 거래일까지)
          + Investing.com 과거 데이터(최근 약 한 달, 당일 값 포함)
- 코스피 지수: Yahoo Finance(yfinance)
- 코스피 투자자별 순매수(억원): 네이버 증권 투자자별 매매동향
- 삼성전자·SK하이닉스 외국인 순매수량(주)·보유율(%)·종가: 네이버 증권
- 고객예탁금·신용잔고·주식형펀드(억원): 네이버 증권 증시자금동향
- 미국 유동성(모두 10억 달러 단위로 저장)
  - 연준 총자산·지급준비금·TGA·RRP·SRF(상설 레포): 세인트루이스 연준 FRED (원자료 연준 H.4.1·뉴욕 연준)
  - MMF 총액: ICI 주간 발표
  - 주식형 펀드+ETF 주간 유출입: ICI 주간 추정치
  - 마진 부채(증권 신용 잔고): FINRA 월간 통계

필요한 Secret
- MER_PASSWORD (필수): 암호화 비밀번호. 없으면 아무것도 쓰지 않고 실패한다.
- KRX_API_KEY  (선택): KRX Open API 인증키.
"""
import argparse
import base64
import bisect
import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from io import BytesIO, StringIO
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "mer.enc.json"
KST = ZoneInfo("Asia/Seoul")
ITER = 600_000                     # PBKDF2-SHA256 반복 횟수 (페이지의 WebCrypto 와 같아야 한다)
YEAR_START = date(2026, 1, 1)      # 개인자금 '올해 고점'과 VKOSPI 연중 흐름의 시작점
FLOW_START = date(2026, 8, 1)      # 투자자별 순매수 첫 수집 시작점 (60거래일 상관계수에 넉넉하게)
STOCKS = {"005930": "삼성전자", "000660": "SK하이닉스"}
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
      "Accept-Language": "ko-KR,ko;q=0.9"}
NAVER_M = "https://m.stock.naver.com"
NAVER = "https://stock.naver.com"


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def num(v):
    """'+9,571' '46.05%' '-2,697,444' 같은 값을 float 로. 못 읽으면 None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return None if isinstance(v, float) and not math.isfinite(v) else float(v)
    s = re.sub(r"[,%+\s원주]", "", str(v)).replace("−", "-")
    try:
        return float(s)
    except ValueError:
        return None


MONTHS = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def parse_date(v):
    e = re.search(r"([A-Z][a-z]{2})\s+(\d{1,2}),\s*(\d{4})", str(v))
    if e and e.group(1) in MONTHS:
        return date(int(e.group(3)), MONTHS[e.group(1)], int(e.group(2)))
    m = re.search(r"(\d{4})[.\-/년]?\s*(\d{1,2})[.\-/월]?\s*(\d{1,2})", str(v))
    if not m:
        return None
    try:
        return date(*(int(x) for x in m.groups()))
    except ValueError:
        return None


def business_days(start, end):
    d = start
    while d <= end:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


def get_json(url, referer, **kw):
    last = None
    for i in range(3):
        try:
            r = requests.get(url, headers={**UA, "Referer": referer}, timeout=25, **kw)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # 잠깐 흔들린 것은 두 번 더 시도
            last = e
            time.sleep(2 * (i + 1))
    raise last


# ------------------------------------------------------------------ 암호화

def derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITER, 32)


def encrypt(payload, password, envelope_extra):
    salt, iv = os.urandom(16), os.urandom(12)
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ct = AESGCM(derive(password, salt)).encrypt(iv, data, None)
    b64 = lambda b: base64.b64encode(b).decode()
    return {"v": 1, **envelope_extra,
            "kdf": {"name": "PBKDF2", "hash": "SHA-256", "iter": ITER, "salt": b64(salt)},
            "iv": b64(iv), "ct": b64(ct)}


def decrypt(env, password):
    salt = base64.b64decode(env["kdf"]["salt"])
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(env["kdf"]["iter"]), 32)
    data = AESGCM(key).decrypt(base64.b64decode(env["iv"]), base64.b64decode(env["ct"]), None)
    return json.loads(data)


# ------------------------------------------------------------------ 출처별 수집

def vk_krx(hist, key, today):
    """KRX Open API 파생상품지수 일별시세에서 '코스피 200 변동성지수'. 전 거래일까지만 나온다."""
    url = "https://data-dbg.krx.co.kr/svc/apis/idx/drvprod_dd_trd"
    recent = today - timedelta(days=10)
    want = [d for d in business_days(YEAR_START, today - timedelta(days=1))
            if d >= recent or hist.get(d, (None, None))[1] != "K"]
    got = 0
    for d in want[-300:]:
        r = requests.get(url, params={"basDd": d.strftime("%Y%m%d")}, headers={"AUTH_KEY": key}, timeout=20)
        if r.status_code == 401:
            raise RuntimeError("KRX 401: 인증키 또는 '파생상품지수 시세정보' 이용신청 승인 확인 필요")
        r.raise_for_status()
        rows = r.json().get("OutBlock_1") or []
        hit = next((x for x in rows if "변동성" in str(x.get("IDX_NM", "")) and "200" in str(x.get("IDX_NM", ""))), None)
        v = num(hit.get("CLSPRC_IDX")) if hit else None
        if v:
            hist[d] = (v, "K")
            got += 1
        time.sleep(0.12)
    return got


def vk_investing(hist):
    """Investing.com 과거 데이터 표(최근 약 한 달). Cloudflare 가 가끔 막아서 주소와 브라우저 흉내를 바꿔 가며 시도한다."""
    from curl_cffi import requests as creq  # 일반 requests 는 Cloudflare 에 자주 막힌다
    urls = ["https://kr.investing.com/indices/kospi-volatility-historical-data",
            "https://www.investing.com/indices/kospi-volatility-historical-data"]
    errors = []
    for url in urls:
        for profile in ("chrome", "safari", "edge", "firefox"):
            try:
                r = creq.get(url, impersonate=profile, timeout=30)
            except Exception as e:
                errors.append(f"{profile}:{type(e).__name__}")
                continue
            if r.status_code != 200:
                errors.append(f"{profile}:{r.status_code}")
                time.sleep(2)
                continue
            best = None
            for t in pd.read_html(StringIO(r.text)):
                cols = " ".join(map(str, t.columns))
                if ("종가" in cols or "Price" in cols) and (best is None or len(t) > len(best)):
                    best = t
            if best is None:
                errors.append(f"{profile}:no-table")
                continue
            ci = [i for i, c in enumerate(best.columns) if "종가" in str(c) or str(c).strip() == "Price"][0]
            got = 0
            for vals in best.itertuples(index=False):
                d, v = parse_date(vals[0]), num(vals[ci])
                if d and v and 5 < v < 200 and hist.get(d, (None, None))[1] != "K":
                    hist[d] = (v, "I")   # KRX 값이 있는 날은 KRX 를 우선한다
                    got += 1
            return got
    raise RuntimeError("Investing 접속 실패: " + ", ".join(errors[-6:]))


def kospi_index(hist):
    df = yf.download("^KS11", period="1y", interval="1d", auto_adjust=False, progress=False, ignore_tz=False)
    s = df["Close"]
    if isinstance(s, pd.DataFrame):
        s = s.iloc[:, 0]
    s = s.dropna()
    idx = pd.DatetimeIndex(s.index)
    if idx.tz is not None:
        idx = idx.tz_convert("Asia/Seoul").tz_localize(None)
    for d, v in zip(idx.normalize(), s.values):
        hist[d.date()] = round(float(v), 2)
    return len(s)


def kospi_naver(hist):
    """야후가 늦게 올리는 최근 코스피 종가를 네이버 증권 지수 시세로 채운다."""
    j = get_json(f"{NAVER_M}/api/index/KOSPI/price?pageSize=20&page=1", NAVER_M + "/")
    items = j if isinstance(j, list) else (j.get("result") or j.get("items") or []) if isinstance(j, dict) else []
    got = 0
    for x in items:
        d = parse_date(x.get("localTradedAt") or x.get("bizdate") or x.get("localDate") or "")
        v = num(x.get("closePrice") or x.get("closePriceRaw"))
        if d and v:
            hist[d] = round(v, 2)
            got += 1
    if not got:
        keys = sorted(items[0].keys())[:20] if items and isinstance(items[0], dict) else type(j).__name__
        raise RuntimeError(f"형식 확인 필요: {keys}")
    return got


def kospi_flows(hist, today, now):
    """하루에 한 번씩 bizdate 로 묻는다. 장 마감 전에는 오늘을 묻지 않는다."""
    last_day = today if now.hour >= 16 else today - timedelta(days=1)
    start = max(FLOW_START, max(hist) - timedelta(days=12)) if hist else FLOW_START
    got = 0
    for d in business_days(start, last_day):
        j = get_json(f"{NAVER_M}/api/index/KOSPI/trend?bizdate={d:%Y%m%d}", NAVER_M + "/")
        bd = parse_date(j.get("bizdate")) if isinstance(j, dict) else None
        row = [num(j.get("personalValue")), num(j.get("foreignValue")), num(j.get("institutionalValue"))] if bd else None
        if bd and any(v not in (None, 0) for v in row):   # 휴장일은 0,0,0 으로 온다
            hist[bd] = row
            got += 1
        time.sleep(0.15)
    return got


def stock_rows(code, hist):
    j = get_json(f"{NAVER_M}/api/stock/{code}/trend?pageSize=60", NAVER_M + "/")
    got = 0
    for x in j if isinstance(j, list) else []:
        d = parse_date(x.get("bizdate"))
        if d:
            hist[d] = [num(x.get("foreignerPureBuyQuant")), num(x.get("foreignerHoldRatio")), num(x.get("closePrice"))]
            got += 1
    return got


def retail_money(hist, today):
    """증시자금동향 차트 API 는 한 번에 두 달 정도만 주므로 50일씩 나눠 연초부터 받는다."""
    start = YEAR_START
    if hist:  # 이미 받은 날은 최근 3주만 다시 확인
        start = max(YEAR_START, max(hist) - timedelta(days=21))
    got = 0
    a = start
    while a <= today:
        b = min(today, a + timedelta(days=50))
        j = get_json(f"{NAVER}/api/domestic/market/trendDeposit/chart?startDate={a:%Y%m%d}&endDate={b:%Y%m%d}",
                     NAVER + "/market/stock/kr/deposit")
        for x in j if isinstance(j, list) else []:
            d = parse_date(x.get("bizdate"))
            row = [num(x.get("customerDeposit")), num(x.get("creditLoan")), num(x.get("beneficiaryCertificateStock"))]
            if d and d >= YEAR_START and row[0] is not None:
                hist[d] = row
                got += 1
        a = b + timedelta(days=1)
        time.sleep(0.3)
    return got


# ------------------------------------------------------------------ 미국 유동성

US_START = date(2021, 1, 1)     # 미국 차트 시작점: RRP 가 차오르기 시작한 해
SRF_START = date(2021, 7, 1)    # 상설 레포(SRF)는 2021년 7월에 생겼다
UA_US = {"User-Agent": UA["User-Agent"], "Accept-Language": "en-US,en;q=0.9"}
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"
ICI = "https://www.ici.org"
FINRA_PAGE = "https://www.finra.org/rules-guidance/key-topics/margin-accounts/margin-statistics"
DIAG = {}   # 원자료 모양. 시험 실행(--selftest-pubkey)에서만 봉인해서 내보낸다


def fetch(url, binary=False):
    """일반 요청이 막히면(403 등) 브라우저 흉내로 한 번 더 시도한다."""
    errors = []
    for i in range(2):
        try:
            r = requests.get(url, headers=UA_US, timeout=45)
            if r.status_code == 200:
                return r.content if binary else r.text
            errors.append(f"req:{r.status_code}")
            if r.status_code == 404:
                raise RuntimeError(f"404 {url}")
        except RuntimeError:
            raise
        except Exception as e:
            errors.append(f"req:{type(e).__name__}")
        time.sleep(2 * (i + 1))
    from curl_cffi import requests as creq
    for profile in ("chrome", "safari"):
        try:
            r = creq.get(url, impersonate=profile, timeout=45)
            if r.status_code == 200:
                return r.content if binary else r.text
            errors.append(f"{profile}:{r.status_code}")
        except Exception as e:
            errors.append(f"{profile}:{type(e).__name__}")
    raise RuntimeError(f"{url.split('/')[2]} 접속 실패: {', '.join(errors)}")


def r1(v):
    return None if v is None else round(v, 1)


def r2(v):
    return None if v is None else round(v, 2)


def billions(s):
    """FRED 는 시리즈마다 백만/10억 달러 단위가 섞여 있다. 크기로 보고 10억 달러로 맞춘다."""
    vals = sorted(abs(v) for v in s.values() if v)
    med = vals[len(vals) // 2] if vals else 0
    return {d: v / 1000 for d, v in s.items()} if med > 50_000 else s


def fred(sid, start=US_START):
    text = fetch(f"{FRED_CSV}?id={sid}&cosd={start.isoformat()}")
    df = pd.read_csv(StringIO(text))
    out = {}
    for d, v in zip(df.iloc[:, 0], df.iloc[:, -1]):
        dd, vv = parse_date(d), num(v)
        if dd and vv is not None and dd >= start:
            out[dd] = vv
    DIAG.setdefault("fred", {})[sid] = {"cols": [str(c) for c in df.columns], "n": len(out),
                                        "tail": [[k.isoformat(), v] for k, v in sorted(out.items())[-4:]]}
    if not out:
        raise RuntimeError(f"{sid}: 빈 응답")
    return out


def us_fed(fed, rrp_daily):
    """수요일 기준 [연준 총자산, 지급준비금, TGA, 그날 RRP] 와 매일 RRP."""
    walcl, res, tga = billions(fred("WALCL")), billions(fred("WRESBAL")), billions(fred("WTREGEN"))
    rrp = billions(fred("RRPONTSYD"))
    for d, v in rrp.items():
        rrp_daily[d] = r2(v)
    days = sorted(rrp)

    def rrp_on(d):  # 그 수요일 값, 휴일이면 바로 앞 영업일 값
        i = bisect.bisect_right(days, d) - 1
        return rrp[days[i]] if i >= 0 and (d - days[i]).days <= 5 else None

    for d in sorted(set(walcl) | set(res) | set(tga)):
        fed[d] = [r1(walcl.get(d)), r1(res.get(d)), r1(tga.get(d)), r2(rrp_on(d))]
    return len(fed)


def srf_nyfed(start):
    url = (f"https://markets.newyorkfed.org/api/rp/results/search.json?startDate={start.isoformat()}"
           f"&endDate={date.today().isoformat()}&operationTypes=Repo")
    j = json.loads(fetch(url))
    ops = (j.get("repo") or {}).get("operations") or []
    DIAG["srf_nyfed"] = {"keys": list(j.keys())[:6], "n": len(ops), "last": ops[-1] if ops else None}
    out = {}
    for op in ops:
        d, amt = parse_date(op.get("operationDate")), num(op.get("totalAmtAccepted"))
        if d and amt is not None:
            out[d] = out.get(d, 0) + amt / 1e9
    return out


def us_srf(srf_daily):
    """SRF 사용액(10억 달러). FRED 가 안 되면 뉴욕 연준 API."""
    try:
        s, src = billions(fred("RPONTTLD", SRF_START)), "fred"
    except Exception as e:
        DIAG["srf_fred_error"] = str(e)[:200]
        s, src = srf_nyfed(SRF_START), "nyfed"
    DIAG["srf_src"] = src
    for d, v in s.items():
        srf_daily[d] = r2(v)
    return len(s)


# --- 엑셀 표 읽기 (ICI·FINRA 는 표 모양이 가끔 바뀌어서 제목 글자로 칸을 찾는다)

def load_book(content):
    """xls·xlsx, 또는 xls 이름을 단 HTML 표를 {시트: [행...]} 로."""
    if content[:2] == b"PK":
        book = pd.read_excel(BytesIO(content), header=None, sheet_name=None, engine="openpyxl")
    elif content[:4] == b"\xd0\xcf\x11\xe0":
        book = pd.read_excel(BytesIO(content), header=None, sheet_name=None, engine="xlrd")
    else:
        tables = pd.read_html(StringIO(content.decode("utf-8", "replace")))
        book = {f"html{i}": t for i, t in enumerate(tables)}
    return {name: [list(r) for r in df.itertuples(index=False)] for name, df in book.items()}


def dump(book, head=45, tail=6, width=18):
    def cell(v):
        if v is None or (isinstance(v, float) and math.isnan(v)):
            return ""
        return str(v)[:40]
    out = {}
    for name, rows in book.items():
        pick = rows[:head] + (rows[-tail:] if len(rows) > head else [])
        out[name] = {"shape": [len(rows), max((len(r) for r in rows), default=0)],
                     "rows": [[cell(c) for c in r[:width]] for r in pick]}
    return out


def cell_date(v):
    if isinstance(v, pd.Timestamp):
        return None if pd.isna(v) else v.date()
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if not isinstance(v, str):
        return None
    s = v.strip()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})", s)
    if m:
        mo, dd, yy = map(int, m.groups())
        try:
            return date(yy + 2000 if yy < 100 else yy, mo, dd)
        except ValueError:
            return None
    m = re.fullmatch(r"([A-Za-z]{3})[a-z]*\.?[-\s']*(\d{2}|\d{4})", s)
    if m and m.group(1).title() in MONTHS:
        yy = int(m.group(2))
        return date(yy + 2000 if yy < 100 else yy, MONTHS[m.group(1).title()], 1)
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})", s)
    if m and 1 <= int(m.group(2)) <= 12:
        return date(int(m.group(1)), int(m.group(2)), 1)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}( 00:00:00)?", s):
        return parse_date(s)
    return None


def text_of(v):
    return v.strip() if isinstance(v, str) else ""


def transpose(rows):
    w = max((len(r) for r in rows), default=0)
    return [[r[j] if j < len(r) else None for r in rows] for j in range(w)]


def date_header(rows):
    """날짜가 가장 많이 들어 있는 행: (행 번호, {열: 날짜})."""
    best = (None, {})
    for i, r in enumerate(rows[:80]):
        ds = {j: cell_date(c) for j, c in enumerate(r)}
        ds = {j: d for j, d in ds.items() if d}
        if len(ds) > len(best[1]):
            best = (i, ds)
    return best


def parse_mmf(book):
    """주(週)가 열로 놓인 표에서 'Total' 행(없으면 그 아래 Retail+Institutional)을 읽는다."""
    for rows in book.values():
        for grid in (rows, transpose(rows)):
            hi, dcols = date_header(grid)
            if len(dcols) < 2:
                continue
            body = grid[hi + 1:]
            for k, r in enumerate(body):
                lab = next((text_of(c).lower() for c in r if text_of(c)), "")
                if not lab.startswith("total") or "retail" in lab or "institution" in lab:
                    continue
                out = {d: num(r[j]) for j, d in dcols.items() if j < len(r) and num(r[j])}
                if len(out) < 2:  # 'Total' 이 제목 줄이면 바로 아래 두 줄을 더한다
                    sub = body[k + 1:k + 3]
                    out = {d: sum(num(x[j]) or 0 for x in sub) for j, d in dcols.items()}
                    out = {d: v for d, v in out.items() if v}
                if len(out) >= 2:
                    return out
    raise RuntimeError("MMF 표 형식 확인 필요")


def parse_flows(book):
    """주(週)가 행으로 놓인 표. 머리글 몇 줄을 이어 붙여 'Equity / Domestic / World' 칸을 찾는다."""
    for rows in book.values():
        for grid in (rows, transpose(rows)):
            counts = {}
            for r in grid:
                for j, c in enumerate(r[:3]):
                    if cell_date(c):
                        counts[j] = counts.get(j, 0) + 1
            if not counts or max(counts.values()) < 4:
                continue
            dj = max(counts, key=counts.get)
            first = next(i for i, r in enumerate(grid) if dj < len(r) and cell_date(r[dj]))
            heads = grid[max(0, first - 6):first]
            width = max(len(r) for r in grid)
            labels = [""] * width
            for h in heads:   # 병합된 묶음 제목(예: Equity)은 오른쪽 칸으로 이어 붙인다
                carry = ""
                for j in range(width):
                    t = text_of(h[j]) if j < len(h) else ""
                    carry = t or carry
                    labels[j] += " " + (t or (carry if j > dj else ""))
            labels = [" ".join(l.split()).lower() for l in labels]
            find = lambda f: next((j for j, l in enumerate(labels) if j != dj and f(l)), None)
            je = find(lambda l: "equity" in l and "domestic" not in l and "world" not in l)
            jdom, jw = find(lambda l: "domestic" in l), find(lambda l: "world" in l)
            DIAG.setdefault("flows_labels", labels[:20])
            if je is None:
                continue
            out = {}
            for r in grid[first:]:
                d = cell_date(r[dj]) if dj < len(r) else None
                if not d:
                    continue
                v = [num(r[j]) if j is not None and j < len(r) else None for j in (je, jdom, jw)]
                if v[0] is not None:
                    out[d] = v
            if len(out) >= 4:
                return out
    raise RuntimeError("펀드 유출입 표 형식 확인 필요")


def parse_margin(book):
    """'Debit Balances in Customers' Securities Margin Accounts' 칸(백만 달러)."""
    for rows in book.values():
        for i, r in enumerate(rows[:40]):
            cols = [j for j, c in enumerate(r) if "debit" in text_of(c).lower()]
            if not cols:
                continue
            jd, out = cols[0], {}
            for rr in rows[i + 1:]:
                d = next((cell_date(c) for c in rr[:3] if cell_date(c)), None)
                v = num(rr[jd]) if jd < len(rr) else None
                if d and v:
                    out[d] = v
            if len(out) > 12:
                return out
    raise RuntimeError("FINRA 표 형식 확인 필요")


def links_on(page, pattern):
    html = fetch(page)
    hrefs = sorted(set(re.findall(r'href="([^"#]+)"', html)))
    return [urljoin(page, h) for h in hrefs if re.search(pattern, h, re.I)]


def ici_mmf(hist):
    """ICI 주간 MMF 총액(10억 달러). 발표 파일에는 최근 20주만 있어서 매번 쌓아 둔다."""
    page = f"{ICI}/research/stats/mmf"
    urls = links_on(page, r"mm_summary_data[^\"]*\.xlsx?$") or [f"{ICI}/mm_summary_data_2025.xls"]
    content = fetch(urls[0], binary=True)
    book = load_book(content)
    DIAG["ici_mmf"] = {"url": urls[0], "magic": content[:8].hex(), "dump": dump(book)}
    got = parse_mmf(book)
    for d, v in got.items():
        hist[d] = r1(v / 1000 if v > 100_000 else v)
    # 지난해 파일이 남아 있는지(1년 전 비교용) 살핀다
    seen = {}
    for y in range(US_START.year, date.today().year + 1):
        u = f"{ICI}/mm_summary_data_{y}.xls"
        if u == urls[0]:
            continue
        try:
            b = load_book(fetch(u, binary=True))
            old = parse_mmf(b)
            seen[y] = [min(old).isoformat(), max(old).isoformat(), len(old)]
            for d, v in old.items():
                hist.setdefault(d, r1(v / 1000 if v > 100_000 else v))
        except Exception as e:
            seen[y] = str(e)[:80]
    DIAG["ici_mmf_years"] = seen
    return len(got)


def ici_flows(hist):
    """ICI 주식형 펀드+ETF 주간 순유입 [주식 합계, 미국 주식, 해외 주식] (10억 달러)."""
    page = f"{ICI}/research/stats/combined_flows"
    urls = links_on(page, r"combined_flows_data[^\"]*\.xlsx?$") or [f"{ICI}/combined_flows_data_{date.today().year}.xls"]
    content = fetch(urls[0], binary=True)
    book = load_book(content)
    DIAG["ici_flows"] = {"url": urls[0], "magic": content[:8].hex(), "dump": dump(book)}
    got = parse_flows(book)
    scale = 1000 if max(abs(v[0]) for v in got.values()) > 2000 else 1   # 백만 달러 → 10억 달러
    for d, v in got.items():
        hist[d] = [r2(x / scale) if x is not None else None for x in v]
    seen = {}
    for y in range(US_START.year, date.today().year):
        u = f"{ICI}/combined_flows_data_{y}.xls"
        if u in urls:
            continue
        try:
            old = parse_flows(load_book(fetch(u, binary=True)))
            seen[y] = [min(old).isoformat(), max(old).isoformat(), len(old)]
            for d, v in old.items():
                hist.setdefault(d, [r2(x / scale) if x is not None else None for x in v])
        except Exception as e:
            seen[y] = str(e)[:80]
    DIAG["ici_flows_years"] = seen
    return len(got)


def finra_margin(hist):
    """FINRA 마진 부채(증권 신용 잔고), 월말 기준 10억 달러."""
    urls = links_on(FINRA_PAGE, r"margin-statistics[^\"]*\.xlsx?$") or \
        ["https://www.finra.org/sites/default/files/2021-03/margin-statistics.xlsx"]
    content = fetch(urls[0], binary=True)
    book = load_book(content)
    DIAG["finra"] = {"url": urls[0], "magic": content[:8].hex(), "dump": dump(book, head=12, tail=14)}
    got = parse_margin(book)
    for d, v in got.items():
        if d >= US_START - timedelta(days=400):
            hist[d] = r1(v / 1000 if v > 50_000 else v)
    return len(got)


def us_probe():
    """시험 실행에서만: MMF 장기 자료 후보(FRED 분기·OFR 월간)를 살펴 DIAG 에 남긴다."""
    for sid in ("MMMFFAQ027S", "BOGZ1FL634090073Q"):
        try:
            fred(sid, date(2020, 1, 1))
        except Exception as e:
            DIAG.setdefault("fred", {})[sid] = str(e)[:120]
    for u in ("https://data.financialresearch.gov/v1/metadata/mnemonics?dataset=mmf",
              "https://data.financialresearch.gov/v1/metadata/search?query=*total*&dataset=mmf"):
        try:
            DIAG.setdefault("ofr", {})[u] = fetch(u)[:4000]
        except Exception as e:
            DIAG.setdefault("ofr", {})[u] = str(e)[:120]


# ------------------------------------------------------------------ 조립

def to_dict(rows, width):
    """[[날짜, 값...], ...] → {date: [값...]}"""
    out = {}
    for r in rows or []:
        d = parse_date(r[0])
        if d:
            out[d] = r[1:1 + width] if width > 1 else r[1]
    return out


def to_rows(d):
    return [[k.isoformat(), *(v if isinstance(v, (list, tuple)) else [v])] for k, v in sorted(d.items())]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--selftest-pubkey", default=os.environ.get("MER_SELFTEST_PUBKEY", ""))
    args = ap.parse_args()
    out_path = Path(args.out)

    password = os.environ.get("MER_PASSWORD", "")
    if len(password) < 8:
        log("MER_PASSWORD 가 없거나 8자 미만이에요. 저장소 Settings > Secrets and variables > Actions 에 등록해 주세요.")
        sys.exit(1)

    prev = {}
    if out_path.exists():
        try:
            prev = decrypt(json.loads(out_path.read_text(encoding="utf-8")), password)
        except Exception as e:
            log(f"이전 파일을 풀지 못해 새로 시작해요 (비밀번호가 바뀌었을 수 있음): {type(e).__name__}")
    ps = prev.get("series", {})

    vk = {d: (v[0], v[1]) for d, v in to_dict(ps.get("vkospi"), 2).items()}
    kospi = to_dict(ps.get("kospi"), 1)
    flows = {d: r for d, r in to_dict(ps.get("flows"), 3).items() if any(v not in (None, 0) for v in r)}
    retail = to_dict(ps.get("retail"), 3)
    stocks = {code: to_dict(ps.get(f"stock_{code}"), 3) for code in STOCKS}
    us_fed_rows, us_rrp = to_dict(ps.get("us_fed"), 4), to_dict(ps.get("us_rrp"), 1)
    us_srf_rows, us_mmf = to_dict(ps.get("us_srf"), 1), to_dict(ps.get("us_mmf"), 1)
    us_flows, us_margin = to_dict(ps.get("us_flows"), 3), to_dict(ps.get("us_margin"), 1)

    now = datetime.now(KST)
    today = now.date()
    status = {}

    def run(name, fn):
        try:
            n = fn()
            status[name] = "ok"
            log(f"{name}: ok ({n} rows fetched)")
        except Exception as e:
            status[name] = "fail"
            log(f"{name}: FAIL {type(e).__name__}: {str(e)[:140]}")

    krx_key = os.environ.get("KRX_API_KEY", "").strip()
    if krx_key:
        run("vkospi_krx", lambda: vk_krx(vk, krx_key, today))
    run("vkospi_investing", lambda: vk_investing(vk))
    run("kospi", lambda: kospi_index(kospi))
    run("kospi_naver", lambda: kospi_naver(kospi))
    run("flows", lambda: kospi_flows(flows, today, now))
    for code in STOCKS:
        run(f"stock_{code}", lambda code=code: stock_rows(code, stocks[code]))
    run("retail", lambda: retail_money(retail, today))
    run("us_fed", lambda: us_fed(us_fed_rows, us_rrp))
    run("us_srf", lambda: us_srf(us_srf_rows))
    run("us_mmf", lambda: ici_mmf(us_mmf))
    run("us_flows", lambda: ici_flows(us_flows))
    run("us_margin", lambda: finra_margin(us_margin))
    if args.selftest_pubkey:
        us_probe()

    keep_from = FLOW_START - timedelta(days=60)
    srf_last = max(us_srf_rows) if us_srf_rows else None
    payload = {
        "v": 1,
        "updatedAt": now.isoformat(timespec="minutes"),
        "status": status,
        "names": STOCKS,
        "series": {
            "vkospi": to_rows({d: [v, s] for d, (v, s) in vk.items()}),
            "kospi": to_rows({d: v for d, v in kospi.items() if d >= keep_from}),
            "flows": to_rows(flows),
            "retail": to_rows(retail),
            **{f"stock_{code}": to_rows(rows) for code, rows in stocks.items()},
            # 미국: 모두 10억 달러. us_fed = [연준 총자산, 지급준비금, TGA, 그날 RRP] (수요일)
            "us_fed": to_rows(us_fed_rows),
            "us_rrp": to_rows(us_rrp),
            "us_srf": to_rows({d: v for d, v in us_srf_rows.items() if v or d == srf_last}),  # 쓴 날만 + 마지막 날
            "us_mmf": to_rows(us_mmf),
            "us_flows": to_rows(us_flows),   # [주식형 합계, 미국 주식, 해외 주식]
            "us_margin": to_rows(us_margin),
        },
    }
    last = {k: (v[-1][0] if v else None) for k, v in payload["series"].items()}
    envelope = encrypt(payload, password, {"updatedAt": payload["updatedAt"], "status": status, "last": last})

    # 같은 비밀번호로 다시 풀리는지 확인한 뒤에만 쓴다
    if decrypt(envelope, password)["updatedAt"] != payload["updatedAt"]:
        raise SystemExit("암호화 확인 실패")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(envelope, separators=(",", ":")), encoding="utf-8")
    for k, v in payload["series"].items():
        log(f"{k}: {len(v)} rows, {v[0][0] if v else None} .. {v[-1][0] if v else None}")

    if args.selftest_pubkey:  # 시험용: 값과 원자료 모양을 공개키로 봉인해서만 로그에 남긴다
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        pem = args.selftest_pubkey.strip()
        if not pem.startswith("-----BEGIN"):   # 한 줄로 넘긴 base64 PEM
            pem = base64.b64decode(pem).decode()
        pub = serialization.load_pem_public_key(pem.encode())
        data = json.dumps({"payload": payload, "diag": DIAG}, ensure_ascii=False, default=str).encode()
        key, iv = AESGCM.generate_key(bit_length=256), os.urandom(12)
        ek = pub.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        blob = base64.b64encode(ek + iv + AESGCM(key).encrypt(iv, data, None)).decode()
        for i in range(0, len(blob), 3000):
            log(f"SEALED sample {i // 3000} {blob[i:i + 3000]}")


if __name__ == "__main__":
    main()
