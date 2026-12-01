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

필요한 Secret
- MER_PASSWORD (필수): 암호화 비밀번호. 없으면 아무것도 쓰지 않고 실패한다.
- KRX_API_KEY  (선택): KRX Open API 인증키.
"""
import argparse
import base64
import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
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

    keep_from = FLOW_START - timedelta(days=60)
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

    if args.selftest_pubkey:  # 시험용: 일부 값을 공개키로 봉인해서만 로그에 남긴다
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        pub = serialization.load_pem_public_key(args.selftest_pubkey.encode())
        data = json.dumps(payload, ensure_ascii=False).encode()
        key, iv = AESGCM.generate_key(bit_length=256), os.urandom(12)
        ek = pub.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        blob = base64.b64encode(ek + iv + AESGCM(key).encrypt(iv, data, None)).decode()
        for i in range(0, len(blob), 3000):
            log(f"SEALED sample {i // 3000} {blob[i:i + 3000]}")


if __name__ == "__main__":
    main()
