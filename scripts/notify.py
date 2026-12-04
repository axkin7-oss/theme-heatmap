"""텔레그램 신호 알림. 아침 묶음 실행(update-all.yml)이 세 대시보드를 새로 고친 뒤 돈다.

신호가 없는 날에도 '새 신호 없음 + 지금 상태'를 무음(소리·진동 없음)으로 보낸다. 잘 돌고 있다는 표시라서
아침에 아무 메시지도 없으면 어딘가 고장 난 것이다. 신호가 있는 날은 신호와 지금 상태를 소리 나게 보낸다.

신호는 조건을 처음 만족한 날 한 번 보내고, 같은 신호는 그 뒤 20거래일 안에는 다시 보내지 않는다.
- VIX 종가 30 이상, 40 이상이 된 날 → '여윳돈 추가 매수 구간' (data/vix.json)
- VKOSPI 50 이상이 된 날 → '금융위기급 변동성' 경고 (data/mer.enc.json)
- VKOSPI 가 40 아래(30대)로 내려온 날 → '외국인 한도 열림 신호' (메르 대시보드의 '30대 진입'과 같은 기준)
- 고객예탁금·신용잔고·주식형펀드가 1개월 전보다 10% 이상 줄어든 날 → '악재에 민감한 장' 주의
  (1개월 전은 메르 대시보드와 같은 계산: 지난달의 같은 날 또는 그 전 가장 가까운 날)

같은 날짜를 두 번 알리지 않도록, 지표마다 어디까지 확인했는지 날짜만 data/alerts-state.json 에 적는다.
장중에 돌면 그날 값은 아직 확정이 아니라서 장이 끝난 날까지만 본다.
저장소와 실행 기록(로그)은 공개라서 로그에는 건수와 날짜만 남기고, 숫자와 신호 이름은 텔레그램에만 보낸다.

필요한 Secret
- TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID: 없으면 아무것도 하지 않고 넘어간다.
- MER_PASSWORD: 없으면 VIX 신호만 본다.

로컬 시험(보내지 않고 화면에만 출력): python scripts/notify.py --dry-run --state 다른곳.json
"""
import argparse
import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
VIX_FILE = ROOT / "data" / "vix.json"
MER_FILE = ROOT / "data" / "mer.enc.json"
STATE_FILE = ROOT / "data" / "alerts-state.json"
KST, NY = ZoneInfo("Asia/Seoul"), ZoneInfo("America/New_York")
SITE = "https://axkin7-oss.github.io/theme-heatmap"
COOL = 20                 # 같은 신호를 다시 보내기까지 최소 거래일
VIX_LEVELS = (30, 40)
VK_HIGH, VK_OPEN = 50, 40
DROP = -0.10              # 개인자금 '급감': 1개월 전보다 10% 이상 감소
RETAIL = ("고객예탁금", "신용잔고", "주식형펀드")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def kday(iso):
    d = date.fromisoformat(iso)
    return f"{d.month}월 {d.day}일"


def pct(x):
    return f"{x * 100:+.1f}%"


# ------------------------------------------------------------------ 자료 읽기

def decrypt(env, password):
    """update_mer.py 의 decrypt 와 같은 방식(PBKDF2-SHA256 → AES-GCM)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt = base64.b64decode(env["kdf"]["salt"])
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(env["kdf"]["iter"]), 32)
    return json.loads(AESGCM(key).decrypt(base64.b64decode(env["iv"]), base64.b64decode(env["ct"]), None))


def complete_through(now):
    """확정된 마지막 날. 한국은 16시, 미국은 뉴욕 16시 30분 전이면 그날을 뺀다."""
    kst, ny = now.astimezone(KST), now.astimezone(NY)
    kr = kst.date() if kst.hour >= 16 else kst.date() - timedelta(days=1)
    us = ny.date() if (ny.hour, ny.minute) >= (16, 30) else ny.date() - timedelta(days=1)
    return kr.isoformat(), us.isoformat()


def load_vix(path, last_ok):
    d = json.loads(path.read_text(encoding="utf-8"))
    rows = [(r[0], float(r[1])) for r in d.get("recent", []) if r[1] is not None and r[0] <= last_ok]
    stats = {s["threshold"]: s for s in d.get("eventSummary", [])}
    return rows, stats, d.get("now", {})


def load_mer(path, password, last_ok):
    s = decrypt(json.loads(path.read_text(encoding="utf-8")), password).get("series", {})
    vk = [(r[0], float(r[1])) for r in s.get("vkospi", []) if r[1] is not None and r[0] <= last_ok]
    retail = [(r[0], list(r[1:4])) for r in s.get("retail", []) if r[0] <= last_ok]
    return vk, retail


# ------------------------------------------------------------------ 신호 찾기

def first_days(cond):
    """조건이 거짓에서 참으로 바뀐 날(순번). 직전에 고른 날로부터 COOL 거래일이 안 지났으면 건너뛴다."""
    out, last = [], None
    for i in range(1, len(cond)):
        if cond[i] and not cond[i - 1] and (last is None or i - last >= COOL):
            out.append(i)
            last = i
    return out


def month_before(iso):
    """메르 대시보드의 monthBefore 와 같다: 지난달 1일 + (일-1)일 (3월 31일 → 3월 3일처럼 넘친다)."""
    d = date.fromisoformat(iso)
    first = date(d.year - 1, 12, 1) if d.month == 1 else date(d.year, d.month - 1, 1)
    return (first + timedelta(days=d.day - 1)).isoformat()


def retail_changes(retail):
    """날짜마다 [1개월 변화, 기준일, 올해 고점 대비] 를 지표별로."""
    out = []
    for i, (d, vals) in enumerate(retail):
        ref = month_before(d)
        j = max((k for k in range(i + 1) if retail[k][0] <= ref), default=0)
        row = []
        for k in range(len(RETAIL)):
            now_v, ref_v = vals[k], retail[j][1][k]
            year = [r[1][k] for r in retail[:i + 1] if r[0][:4] == d[:4] and r[1][k]]
            row.append((now_v / ref_v - 1 if now_v and ref_v else None, retail[j][0],
                        now_v / max(year) - 1 if now_v and year else None))
        out.append(row)
    return out


def vix_signals(rows, stats):
    dates, v = [d for d, _ in rows], [x for _, x in rows]
    hits = {}
    for level in VIX_LEVELS:
        for i in first_days([x >= level for x in v]):
            hits.setdefault(i, []).append(level)
    out = []
    for i, levels in hits.items():
        level = max(levels)
        s = stats.get(level, {})
        lines = [f"📈 VIX {level} 돌파 · 여윳돈 추가 매수 구간",
                 f"{kday(dates[i])} VIX 종가 {v[i]:.2f} (전날 {v[i - 1]:.2f})"
                 + (" · 30과 40을 하루에 함께 넘었어요" if len(levels) > 1 else "")]
        if s.get("med1") is not None:
            lines.append(f"과거 VIX가 오랜만에 {level}을 넘은 다음 날 산 SPY의 1년 뒤: 중앙값 {s['med1']:+.1f}%, "
                         f"플러스 {s['pos1']:.0f}% (1993년 이후 {s['n1']}번)")
        lines.append(f"{SITE}/vix/")
        out.append((dates[i], "\n".join(lines)))
    return out


def vkospi_signals(rows):
    dates, v = [d for d, _ in rows], [x for _, x in rows]
    out = []
    for i in first_days([x >= VK_HIGH for x in v]):
        out.append((dates[i], "\n".join([
            f"🚨 VKOSPI {VK_HIGH} 돌파 · 금융위기급 변동성",
            f"{kday(dates[i])} VKOSPI {v[i]:.2f} (전날 {v[i - 1]:.2f}) · 하루 예상 폭 ±{v[i] / 16:.1f}%",
            f"{SITE}/mer/"])))
    for i in first_days([x < VK_OPEN for x in v]):
        where = "30대로" if v[i] >= 30 else f"{VK_OPEN} 아래로"
        out.append((dates[i], "\n".join([
            f"🟢 VKOSPI {where} 하락 · 외국인 한도 열림 신호",
            f"{kday(dates[i])} VKOSPI {v[i]:.2f} (전날 {v[i - 1]:.2f}) · 외국인 투자한도가 평상시(20)의 "
            f"{20 / v[i] * 100:.0f}%까지 회복",
            f"{SITE}/mer/"])))
    return out


def retail_signals(retail):
    ch = retail_changes(retail)
    by_day = {}
    for k, name in enumerate(RETAIL):
        for i in first_days([c[k][0] is not None and c[k][0] <= DROP for c in ch]):
            m, ref, peak = ch[i][k]
            by_day.setdefault(i, []).append(f"· {name} {pct(m)}" + (f" (올해 고점 대비 {pct(peak)})" if peak is not None else ""))
    out = []
    for i, items in sorted(by_day.items()):
        ref = ch[i][0][1]
        out.append((retail[i][0], "\n".join([
            "⚠️ 개인자금 급감 · 악재에 민감한 장 주의",
            f"{kday(retail[i][0])} 기준, 1개월 전({kday(ref)})보다 10% 넘게 줄었어요",
            *items,
            f"{SITE}/mer/"])))
    return out


# ------------------------------------------------------------------ 지금 상태(매일 요약·연결 확인·시험용)

def state_lines(vix, vix_now, vk, retail):
    lines = []
    if vix:
        d, x = vix[-1]
        below = (vix_now.get("below") or {}).get("30") if vix_now.get("date") == d else None
        lines.append(f"· VIX {x:.2f} ({kday(d)})" + ("" if below is None else ", 30 이상" if below == 0
                                                       else f", 30 아래 {below}거래일째"))
    if vk:
        d, x = vk[-1]
        zone = "금융위기·코로나급" if x >= 50 else "변동성이 큰 장" if x >= 30 else "평상시 범위"
        lines.append(f"· VKOSPI {x:.2f} ({kday(d)}) · {zone}, 외국인 한도 "
                     + ("열림(40 미만)" if x < VK_OPEN else "아직 닫힘(40 이상)"))
    if retail:
        last = retail_changes(retail)[-1]
        parts = [f"{name} {pct(c[0])}" for name, c in zip(RETAIL, last) if c[0] is not None]
        if parts:
            lines.append(f"· 1개월 변화 ({kday(retail[-1][0])}): " + ", ".join(parts))
    if not (vk or retail):
        lines.append("· VKOSPI·개인자금: 메르 자료를 읽지 못했어요(MER_PASSWORD 확인)")
    return lines


def status_text(title, vix, vix_now, vk, retail):
    return "\n".join([
        title,
        "매일 아침 8시 대시보드를 새로 고친 뒤 지금 상태를 무음으로 보내고, 아래 신호가 새로 생기면 소리 나게 알려 드려요.",
        f"· VIX {VIX_LEVELS[0]}·{VIX_LEVELS[1]} 돌파 → 여윳돈 추가 매수 구간",
        f"· VKOSPI {VK_HIGH} 돌파 → 금융위기급 변동성",
        "· VKOSPI 30대로 하락 → 외국인 한도 열림 신호",
        "· 개인자금 3대 지표가 1개월 전보다 10% 넘게 감소 → 악재에 민감한 장",
        "",
        "지금 상태",
        *state_lines(vix, vix_now, vk, retail)])


def daily_text(now, vix, vix_now, vk, retail):
    """신호가 없는 날의 짧은 요약(무음으로 보낸다)."""
    k = now.astimezone(KST)
    return "\n".join([f"📋 {k.month}월 {k.day}일 점검 · 새 신호 없음", *state_lines(vix, vix_now, vk, retail)])


# ------------------------------------------------------------------ 보내기

def send(token, chat_id, text, silent=False):
    msg = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
    if silent:
        msg["disable_notification"] = True   # 소리·진동 없이 도착한다
    body = json.dumps(msg).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body,
                                 headers={"Content-Type": "application/json"})
    last = None
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                j = json.loads(r.read())
            if j.get("ok"):
                return
            last = f"API {j.get('description')}"
        except urllib.error.HTTPError as e:   # 주소에 토큰이 들어 있어서 오류 메시지만 남긴다
            try:
                desc = json.loads(e.read()).get("description", "")
            except Exception:
                desc = ""
            last = f"HTTP {e.code} {desc}"
            if e.code in (400, 401, 403, 404):   # 설정 문제는 다시 해도 같다
                break
        except Exception as e:
            last = type(e).__name__
        time.sleep(3 * (i + 1))
    hint = " (봇에게 /start 를 먼저 보냈는지, TELEGRAM_CHAT_ID 가 맞는지 확인)" if "chat not found" in str(last) else ""
    raise RuntimeError(f"텔레그램 전송 실패: {last}{hint}")


def chunks(blocks, limit=3800):
    """텔레그램 한 메시지는 4096자까지라 넉넉히 나눈다."""
    out, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) + 2 > limit:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{b}" if cur else b
    if cur:
        out.append(cur)
    return out


# ------------------------------------------------------------------ 실행

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true", default=os.environ.get("NOTIFY_TEST", "").lower() == "true",
                    help="지금 상태 요약을 시험 메시지로 보낸다")
    ap.add_argument("--dry-run", action="store_true", help="보내지 않고 화면에 출력 (로컬 시험용)")
    ap.add_argument("--state", help=f"확인한 날짜 기록 파일 (기본 {STATE_FILE.relative_to(ROOT)}; --dry-run 때는 줘야만 쓴다)")
    ap.add_argument("--vix", default=str(VIX_FILE))
    ap.add_argument("--mer", default=str(MER_FILE))
    ap.add_argument("--now", help="시험용 현재 시각 (예: 2026-12-03T08:00+09:00)")
    args = ap.parse_args()

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not args.dry_run and not (token and chat_id):
        log("텔레그램 Secret(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)이 없어 이번에는 건너뛰어요.")
        return

    now = datetime.fromisoformat(args.now) if args.now else datetime.now(KST)
    kr_ok, us_ok = complete_through(now)

    vix, stats, vix_now = [], {}, {}
    if Path(args.vix).exists():
        vix, stats, vix_now = load_vix(Path(args.vix), us_ok)
    vk, retail = [], []
    password = os.environ.get("MER_PASSWORD", "")
    if not password:
        log("MER_PASSWORD 가 없어 VKOSPI·개인자금 신호는 건너뛰어요.")
    elif Path(args.mer).exists():
        try:
            vk, retail = load_mer(Path(args.mer), password, kr_ok)
        except Exception as e:
            log(f"메르 자료를 풀지 못해 VKOSPI·개인자금 신호는 건너뛰어요: {type(e).__name__}")

    state_path = Path(args.state) if args.state else STATE_FILE
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else None
    first_run = state is None
    state = dict(state or {})

    blocks = []
    for name, rows, find in (("vix", vix, lambda: vix_signals(vix, stats)),
                             ("vkospi", vk, lambda: vkospi_signals(vk)),
                             ("retail", retail, lambda: retail_signals(retail))):
        if not rows:
            continue
        last = rows[-1][0]
        seen = state.get(name)
        if seen:   # 처음 보는 지표는 지금까지를 확인한 것으로 치고 다음 날부터 알린다
            blocks += [(d, text) for d, text in find() if d > seen]
        state[name] = max(seen or last, last)
        log(f"{name}: checked through {state[name]}")
    blocks.sort(key=lambda b: b[0])

    messages = []   # (글, 무음 여부)
    if first_run or args.test:
        title = "✅ 텔레그램 알림이 연결됐어요" if first_run and not args.test else "✅ 텔레그램 알림 시험 메시지"
        messages.append((status_text(title, vix, vix_now, vk, retail), False))
    if blocks:
        head = f"📬 투자 대시보드 신호 ({now.astimezone(KST).month}월 {now.astimezone(KST).day}일 확인)"
        tail = [] if messages else ["\n".join(["지금 상태", *state_lines(vix, vix_now, vk, retail)])]
        messages += [(m, False) for m in chunks([head] + [text for _, text in blocks] + tail)]
    elif not messages:   # 신호가 없는 날에도 잘 돌고 있다는 표시로 지금 상태를 조용히 보낸다
        messages.append((daily_text(now, vix, vix_now, vk, retail), True))

    for m, silent in messages:
        if args.dry_run:
            print(("[무음] " if silent else "") + m, end="\n\n" + "-" * 40 + "\n", flush=True)
        else:
            send(token, chat_id, m, silent)
    sent = 0 if args.dry_run else len(messages)
    log(f"alerts: {len(blocks)}, messages sent: {sent} (silent {sum(s for _, s in messages) if sent else 0})")

    # 보낸 뒤에만 기록한다. 보내다 실패하면 다음 실행 때 다시 시도한다.
    if args.dry_run and not args.state:
        return
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        log(str(e))
        sys.exit(1)
