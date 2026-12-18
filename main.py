# -*- coding: utf-8 -*-
"""국제정세 신호 검증 엔진 — 매매 연결 없음(기록·측정 전용).

사용:
  python main.py auto                 # 크론용: 매시간 수집·판단, MEASURE_HOUR_KST에 측정·요약
  python main.py collect              # 수집·판단만
  python main.py measure              # 측정·요약만
  python main.py collect --dry-run    # 시트 없이 콘솔 출력(LLM 키 필요)
  python main.py collect --dry-run --mock-llm sample.json   # LLM 없이 파이프라인 점검
"""
import argparse
import json
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import classifier
from classifier import classify, prompt_version, provider_tag, screen, validate
from config import KST, load_config
from measure import HORIZONS, iso_week, measure_one, measure_simple, parse_kst, summarize
from news import collect

ROOT = Path(__file__).parent
def _load_universe():
    """우선순위: Secret PRIVATE_UNIVERSE → private/universe.json(.gitignore) → universe.sample.json(공개용 최소본)."""
    import os
    raw = os.environ.get("PRIVATE_UNIVERSE", "").strip()
    if raw:
        return json.loads(raw)
    for f in (ROOT / "private" / "universe.json", ROOT / "universe.sample.json"):
        if f.exists():
            if f.name.endswith("sample.json"):
                if os.environ.get("GITHUB_ACTIONS"):
                    raise RuntimeError("Secret PRIVATE_UNIVERSE 미등록 — 중단")
                print("[main] 경고: 비공개 유니버스 없음 → 샘플 유니버스로 실행(로컬 전용)")
            return json.loads(f.read_text(encoding="utf-8"))
    raise FileNotFoundError("유니버스 파일 없음")


UNIVERSE = _load_universe()
CODE_SECTOR = {r["code"]: sec for sec, rows in UNIVERSE["sectors"].items() for r in rows}
ABSOLUTE_SECTORS = {sec for sec in UNIVERSE["sectors"] if sec.startswith("ETF_")}
BASKETS = json.loads((ROOT / "baskets.json").read_text(encoding="utf-8"))["baskets"]
SEEN_KEEP_HOURS = 12
SEEN_CHUNK = 40000  # 구글시트 셀 한도 50,000자 → 청크 분할 저장(12시간×150건 ≈ 1,800해시)


def _load_seen(sheet):
    """seen_news: 'hash:epoch분' 쉼표 문자열을 seen_news#0..N 청크로 저장. 구형(JSON dict) 키도 읽음."""
    seen = {}
    old = sheet.get_state("seen_news", {})
    if isinstance(old, dict):
        seen.update({h: float(v) for h, v in old.items()})
    for r in sheet.records("_state"):
        if str(r["key"]).startswith("seen_news#"):
            try:
                body = json.loads(r["value"]) or ""
            except Exception:
                body = ""
            for tok in str(body).split(","):
                h, _, m = tok.partition(":")
                if h and m.isdigit():
                    seen[h] = int(m) * 60.0
    return seen


def _save_seen(sheet, seen):
    body = ",".join(f"{h}:{int(v // 60)}" for h, v in seen.items())
    # 청크 경계에서 토큰이 잘리지 않게 쉼표 기준으로 분할
    chunks, cur = [], []
    size = 0
    for tok in body.split(",") if body else []:
        if size + len(tok) + 1 > SEEN_CHUNK and cur:
            chunks.append(",".join(cur)); cur, size = [], 0
        cur.append(tok); size += len(tok) + 1
    chunks.append(",".join(cur))
    prev = sum(1 for r in sheet.records("_state") if str(r["key"]).startswith("seen_news#"))
    for i in range(max(len(chunks), prev)):
        sheet.set_state(f"seen_news#{i}", chunks[i] if i < len(chunks) else "")
    sheet.set_state("seen_news", {})  # 구형 키 비움(셀 한도 초과 방지)
RECENT_EVENT_HOURS = 72


def now_kst():
    return datetime.now(KST)


def telegram(cfg, text):
    if not (cfg.get("TELEGRAM_BOT_TOKEN") and cfg.get("TELEGRAM_CHAT_ID")):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{cfg['TELEGRAM_BOT_TOKEN']}/sendMessage",
                      json={"chat_id": cfg["TELEGRAM_CHAT_ID"], "text": text[:4000],
                            "disable_web_page_preview": True}, timeout=10)
    except Exception as e:
        print(f"[telegram] 실패: {type(e).__name__}")  # URL에 봇토큰 포함 → 메시지 출력 금지


_SECRET_KEY_RE = re.compile(r"(KEY|SECRET|TOKEN|PASS|SHEET_ID|CHAT_ID)$", re.I)


def _redact(text, cfg):
    """공개 저장소 로그·시트 오류 셀 대비: 비밀스러운 설정값이 출력에 섞이면 가림.
    고정 목록이 아니라 이름이 KEY/SECRET/TOKEN/PASS/SHEET_ID/CHAT_ID로 끝나는 모든 값 + 서비스계정 private_key.
    (2026-10-30 DART 접속 오류 메시지에 URL 쿼리의 DART_API_KEY가 그대로 실행로그 셀에 남은 사고의 재발 방지.)"""
    vals = []
    for k, v in (cfg or {}).items():
        if isinstance(v, dict):
            for kk, vv in v.items():
                if isinstance(vv, str) and ("key" in kk.lower() or "secret" in kk.lower()):
                    vals.append(vv)
        elif isinstance(v, str) and _SECRET_KEY_RE.search(str(k)):
            vals.append(v)
    for v in sorted({v for v in vals if len(v) > 6}, key=len, reverse=True):
        text = text.replace(v, "***")
    text = re.sub(r"(crtfc_key|client_secret|api_key|apikey|key|token)=([^&\s'\"]+)", r"\1=***", text, flags=re.I)
    return text


def is_session(t):
    return t.weekday() < 5 and (9, 0) <= (t.hour, t.minute) <= (15, 30)


# ───────────────────────── 수집·판단 ─────────────────────────
def _account_usage(cfg, sheet, t):
    """이번 실행의 LLM 토큰 → 비용 추정 → _state['usage_YYYY-MM'] 누적. 반환: 실행로그용 문자열."""
    calls = classifier.USAGE[:]
    classifier.USAGE.clear()
    if not calls:
        return ""
    prices = cfg.get("PRICES_PER_MTOK", {})
    tin = sum(c[1] for c in calls)
    tout = sum(c[2] for c in calls)
    usd = 0.0
    for model, i, o in calls:
        p = prices.get(model) or next((v for k, v in prices.items() if model.startswith(k)), [0, 0])
        usd += i * p[0] / 1e6 + o * p[1] / 1e6
    key = f"usage_{t.strftime('%Y-%m')}"
    empty = {"in": 0, "out": 0, "usd": 0.0, "calls": 0, "since": t.strftime("%Y-%m-%d %H:%M")}
    acc = (sheet.get_state(key, None) if sheet else None) or empty
    acc = {"in": acc["in"] + tin, "out": acc["out"] + tout, "usd": round(acc["usd"] + usd, 4),
           "calls": acc["calls"] + len(calls), "since": acc.get("since") or empty["since"]}
    if sheet:
        sheet.set_state(key, acc)
    return f"{tin}/{tout} ${usd:.3f} | 이달 ${acc['usd']:.2f}"


def _usage_line(cfg, sheet, t):
    """일일요약용: 이달 누적·월말 추정·예산 대비. 80% 초과 시 경고 문구."""
    acc = sheet.get_state(f"usage_{t.strftime('%Y-%m')}", None)
    if not acc:
        return ""
    import calendar
    dim = calendar.monthrange(t.year, t.month)[1]
    since = datetime.strptime(acc.get("since") or t.strftime("%Y-%m-%d %H:%M"), "%Y-%m-%d %H:%M").replace(tzinfo=KST)
    tracked_days = max((t - since).total_seconds() / 86400, 0.5)  # 집계 시작 이후 일수 기준으로 월 환산
    proj = acc["usd"] / tracked_days * dim
    budget = cfg["API_MONTHLY_BUDGET_USD"]
    line = f"API 이달 ${acc['usd']:.2f} ({acc['calls']}회, 입력 {acc['in']//1000}k/출력 {acc['out']//1000}k 토큰) → 월말 추정 ${proj:.0f} / 예산 ${budget:.0f}"
    if proj > budget * 0.8:
        line = "⚠ 예산 80% 초과 전망 — " + line
    return line


class _Snap:
    """신호 시점 가격 스냅샷(실행당 1회 조회·캐시). 실패해도 기록은 계속(빈 칸)."""
    def __init__(self):
        self.c = {}

    def get(self, sym):
        if sym not in self.c:
            from prices import latest
            try:
                self.c[sym] = latest(sym)
            except Exception as e:
                print(f"[snap] {sym} 실패: {type(e).__name__}")
                self.c[sym] = ("", "")
        return self.c[sym]


def _basket_rows(sid, ts, ev, pver, snap):
    """사건 영향종목의 섹터별 고정 바구니(ETF+대표) → 신호시점 가격·KOSPI·S&P500 스냅샷 행."""
    dirs = {}
    for im in ev["impacts"]:
        sec = CODE_SECTOR.get(im["code"])
        if sec and sec not in ABSOLUTE_SECTORS and sec in BASKETS:
            dirs.setdefault(sec, []).append(im["direction"])
    rows, used = [], set()
    k_px, s_px = snap.get("KOSPI")[0], snap.get("SPX")[0]
    for si, (sec, ds) in enumerate(dirs.items()):
        net = sum(1 if d == "+" else -1 for d in ds)
        d = "+" if net > 0 else "-" if net < 0 else "±"  # ±: 같은 섹터에 +/−가 섞임 → 기록만 하고 집계 제외
        for j, it in enumerate(BASKETS[sec]):
            if it["code"] in used:  # 같은 ETF가 두 섹터에 쓰이는 경우(헬스케어: 바이오·제약) 한 신호에 1회만
                continue
            used.add(it["code"])
            p, pd = snap.get(it["code"])
            rows.append([f"{sid}-B{si}{j}", sid, ts, sec, it["role"], d, it["code"], it["name"], pver,
                         p, pd, k_px, s_px] + [""] * 17 + ["대기", ts])
    return rows


def run_collect(cfg, sheet, mock_llm=None):
    t = now_kst()
    ts = t.strftime("%Y-%m-%d %H:%M")

    seen = _load_seen(sheet) if sheet else {}
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=SEEN_KEEP_HOURS)).timestamp()
    seen = {h: v for h, v in seen.items() if v >= cutoff}

    recent_by_ver = {}
    if sheet:
        lim = (t - timedelta(hours=RECENT_EVENT_HOURS)).strftime("%Y-%m-%d %H:%M")
        for r in sheet.records("신호로그"):
            if str(r["판단시각(KST)"]) >= lim:
                recent_by_ver.setdefault(str(r["프롬프트버전"]), []).append(
                    {"event_key": r["사건키"], "summary": r["사건요약"]})

    headlines = collect(cfg, set(seen))
    raw_headlines = list(headlines)
    returns = sheet.get_state("recent_returns", {}) if sheet else {}
    returns = {k: tuple(v) for k, v in returns.get("data", {}).items()}
    print(f"[collect] 신규 헤드라인 {len(headlines)}건, 수익률스냅샷 {len(returns)}종목")

    # 1차 선별(저가 모델): 무관 뉴스 제거 → 본 판단 토큰 절감. 0건이면 본 판단 호출 자체를 건너뜀(조용한 시간대 비용 0).
    n_raw, screen_note = len(headlines), ""
    if headlines and not mock_llm:
        try:
            headlines, smodel = screen(cfg, headlines)
            screen_note = f"→{len(headlines)}"
            print(f"[screen] {n_raw} → {len(headlines)}건 ({smodel})")
        except Exception as e:
            screen_note = "→스크리너실패(전체통과)"
            print(f"[screen] 실패 → fail-open: {type(e).__name__}")

    providers = ["mock"] if mock_llm else cfg["PROVIDERS"]
    if not headlines:
        providers = []
    sig_rows, meas_rows, alerts, dropped_all, primary_events = [], [], [], [], []
    bask_rows, snap = [], _Snap()
    for pi, prov in enumerate(providers):
        pver = "mock" if mock_llm else prompt_version(cfg, UNIVERSE, prov)
        # 같은 모델 계열(태그)의 최근 사건 전체 — 버전이 바뀌어도(쿼리·유니버스 수정) 진행 중 사건을 '신규'로 재기록하지 않게.
        tag = pver.split("-")[0]
        recent = [e for v, evs in recent_by_ver.items() if v == pver or v.startswith(tag + "-") for e in evs]
        try:
            if mock_llm:
                raw = json.loads(Path(mock_llm).read_text(encoding="utf-8"))
                events, dropped = validate(raw, headlines, UNIVERSE, {e["event_key"] for e in recent},
                                           cfg["MIN_MATERIALITY"])
                model = "mock"
            else:
                events, dropped, model = classify(cfg, headlines, recent, UNIVERSE, returns, prov)
        except Exception as e:
            # 그림자 모델 실패가 주 모델 기록을 막으면 안 됨 — 기록 후 계속
            dropped_all.append(f"{prov}:오류:{type(e).__name__}")
            if pi == 0:
                raise
            continue
        dropped_all += [f"{prov}:{d}" for d in dropped]
        if pi == 0:
            primary_events = events
        for k, ev in enumerate(events):
            sid = f"S{t.strftime('%y%m%d%H%M')}-{'moc' if mock_llm else provider_tag(cfg, prov)}{k}"
            titles = " / ".join(n["title"] for n in ev["news"][:3])
            links = " ".join(n["link"] for n in ev["news"][:3])
            sig_rows.append([sid, ts, ev["event_key"], ev["category"], ev["summary"], ev["materiality"],
                             ev["horizon_days"], "장중" if is_session(t) else "장외", titles, links, model, pver])
            for j, im in enumerate(ev["impacts"]):
                meas_rows.append([f"{sid}-{j}", sid, ts, ev["category"], ev["summary"], im["direction"],
                                  im["confidence"], im["code"], im["name"], im["rationale"], pver]
                                 + [""] * 16 + ["대기", ts]
                                 + [snap.get(im["code"])[0], snap.get("KOSPI")[0], snap.get("SPX")[0]] + [""] * 6)
                if pi == 0 and im["confidence"] >= cfg["ALERT_MIN_CONFIDENCE"]:
                    alerts.append(f"{im['direction']} {im['name']}({im['code']}) 확신{im['confidence']} — {im['rationale']}")
            bask_rows += _basket_rows(sid, ts, ev, pver, snap)

    if sheet:
        # 원문 보관(별도 시트·월별 탭): 프롬프트를 바꿔도 같은 뉴스로 재채점(오프라인)할 수 있게
        sheet.append_archive(t.strftime("%Y-%m"),
                             [[ts, h["id"], h["ts_kst"], h["source"], h["lang"], h["title"], h["link"], h["hash"]]
                              for h in raw_headlines])
        sheet.append("신호로그", sig_rows)
        sheet.append("측정", meas_rows)
        sheet.append("바구니", bask_rows)
        now_ts = datetime.now(timezone.utc).timestamp()
        for h in raw_headlines:
            seen[h["hash"]] = now_ts
        _save_seen(sheet, seen)
        usage = _account_usage(cfg, sheet, t)
        sheet.append("실행로그", [[ts, "collect", f"{n_raw}{screen_note}", len(sig_rows), len(meas_rows), "",
                                 "; ".join(dropped_all)[:500], "", usage]])
    else:
        for h in raw_headlines[:15]:
            print(f"  {h['id']} {h['ts_kst']} [{h['source']}] {h['title']}")
        print("── 신호로그 ──")
        for r in sig_rows:
            print("  ", r[:8], r[-1])
        print("── 측정(신규) ──")
        for r in meas_rows:
            print("  ", r[:11])
        print(f"── 바구니 {len(bask_rows)}행 ──")
        for r in bask_rows[:12]:
            print("  ", r[:13])
        print("── 제외 ──", dropped_all)

    if alerts:
        telegram(cfg, f"[신호검증] {ts} 신규 사건 {len(primary_events)}건\n" +
                 "\n".join(f"• {e['summary']}" for e in primary_events) + "\n\n고확신 종목:\n" + "\n".join(alerts) +
                 "\n(기록 전용 — 매매 아님)")
    return len(sig_rows), len(meas_rows)


# ───────────────────────── 측정·요약 ─────────────────────────
MEAS_COL_START = "L"  # 기준일 ~ 갱신시각 (L..AC)


def _snapshot_returns(sheet, t):
    """유니버스 전체의 최근 5/20영업일 수익률을 하루 1회 저장 → 매시간 collect가 LLM에 제공(시세 호출 70회/일로 제한)."""
    from prices import daily_closes
    snap, fails = {}, 0
    for code in CODE_SECTOR:
        try:
            px = daily_closes(code)
            days = sorted(px)
            if len(days) > 20:
                snap[code] = (round((px[days[-1]] / px[days[-6]] - 1) * 100, 2),
                              round((px[days[-1]] / px[days[-21]] - 1) * 100, 2))
        except Exception:
            fails += 1
    sheet.set_state("recent_returns", {"asof": t.strftime("%Y-%m-%d %H:%M"), "data": snap})
    print(f"[snapshot] 수익률 {len(snap)}종목, 실패 {fails}")


DART_VERSION = "dart-v1"
DART_LOOKBACK_DAYS = 3  # 18시 실행이 빠진 날(LLM 크레딧 소진·장애 등)의 공시를 다음 실행이 받아 적는다. 월 단위 dedupe라 중복 없음.


def run_dart(cfg, sheet, t):
    """최근 DART_LOOKBACK_DAYS일 접수 DART 기업행동 공시 → 신호로그·측정 행(버전 dart-v1). 측정은 기존 run_measure가 수행. 하루 1회(18시).
    따라잡기 날(어제·그제)의 신호시각은 그날 18:00으로 적어 기준일(다음 거래일)이 정상 실행과 같게 한다. 신호시점가는 그 시각 값이 아니므로 비운다."""
    import dart
    ts_run = t.strftime("%Y-%m-%d %H:%M")
    seen = sheet.get_state("dart_seen", {}) or {}
    cutoff = (t - timedelta(days=60)).strftime("%Y%m%d")
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    snap = _Snap()
    sig_rows, meas_rows, errs, n_events, n_catchup = [], [], [], 0, 0
    for back in range(DART_LOOKBACK_DAYS - 1, -1, -1):  # 오래된 날부터
        day = t - timedelta(days=back)
        d = day.strftime("%Y%m%d")
        try:
            events = dart.fetch_events(cfg, d)
        except Exception as e:
            errs.append(f"{d}:{_redact(f'{e}', cfg)[:120]}")
            continue
        n_events += len(events)
        catchup = back > 0
        ts = day.strftime("%Y-%m-%d 18:00") if catchup else ts_run
        for i, ev in enumerate(events):
            key = f"{ev['code']}_{ev['kind']}_{d[:6]}"  # 같은 종목·분류·월 1회(정정 공시 중복 방지 — 백테스트와 동일)
            if key in seen:
                continue
            seen[key] = d
            n_catchup += int(catchup)
            sid = f"D{day.strftime('%y%m%d')}-{ev['kind'][:4].lower()}{i}"
            link = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={ev['rcept_no']}"
            sig_rows.append([sid, ts, f"DART_{ev['kind']}_{ev['code']}_{d}", "기업_공시", f"{ev['corp']} {ev['report']}", 3, 20,
                             "장외", ev["report"], link, "dart", DART_VERSION])
            snapv = ["", "", ""] if catchup else [snap.get(ev["code"])[0], snap.get("KOSPI")[0], snap.get("SPX")[0]]
            meas_rows.append([f"{sid}-0", sid, ts, "기업_공시", f"{ev['corp']} {ev['report']}", ev["direction"], 3,
                              ev["code"], ev["corp"], ev["kind"], DART_VERSION] + [""] * 16 + ["대기", ts_run]
                             + snapv + [""] * 6)
    if errs and n_events == 0 and not sig_rows:
        sheet.append("실행로그", [[ts_run, "dart", "", "", "", "", "", "; ".join(errs)[:300], ""]])
        return 0
    sheet.append("신호로그", sig_rows)
    sheet.append("측정", meas_rows)
    sheet.set_state("dart_seen", seen)
    note = f"공시 {n_events}" + (f"(따라잡기 {n_catchup})" if n_catchup else "")
    sheet.append("실행로그", [[ts_run, "dart", note, len(sig_rows), len(meas_rows), "", "", "; ".join(errs)[:300], ""]])
    print(f"[dart] {note}건 → 신규 신호 {len(sig_rows)}")
    return len(sig_rows)


def run_measure(cfg, sheet):
    t = now_kst()
    ts = t.strftime("%Y-%m-%d %H:%M")
    recs = sheet.records("측정")
    updates, done_rows, n_upd, errs = [], [], 0, []
    for i, r in enumerate(recs, start=2):
        if r["상태"] == "완료":
            done_rows.append(r)
            continue
        try:
            code = str(r["종목코드"]).zfill(6)
            m = measure_one(parse_kst(str(r["판단시각(KST)"])), code, r["방향"], t,
                            absolute=CODE_SECTOR.get(code) in ABSOLUTE_SECTORS)
        except Exception as e:
            errs.append(f"{r['측정ID']}:{e}")
            continue
        vals = [m["base_date"] or "", m["base"] if m["base"] is not None else "",
                m["beta"] if m["beta"] is not None else "", m["pre"] if m["pre"] is not None else ""]
        for key in ("r", "b", "x", "s"):
            vals += [m[f"{key}{h}"] if m[f"{key}{h}"] is not None else "" for h in HORIZONS]
        vals += [m["status"], ts]
        updates.append((i, MEAS_COL_START, vals))
        n_upd += 1
        try:
            ms = measure_simple(parse_kst(str(r["판단시각(KST)"])), code, t)
            sv = [ms[f"{k}{h}"] if ms[f"{k}{h}"] is not None else "" for k in ("xk", "xs") for h in HORIZONS]
            updates.append((i, "AG", sv))
            r.update({f"단순초과K{h}d": ms[f"xk{h}"] for h in HORIZONS})
        except Exception as e:
            errs.append(f"{r['측정ID']}:단순:{e}")
        r.update({f"방향보정{h}d": m[f"s{h}"] for h in HORIZONS})
        r.update({f"초과{h}d%": m[f"x{h}"] for h in HORIZONS})
        r["판단→기준%"] = m["pre"]
        r["기준일"] = m["base_date"]
        done_rows.append(r)
    sheet.update_rows("측정", updates)

    # 섹터 바구니: 단순 지수 대비 초과(종목%−KOSPI%, 종목%−S&P500%)
    b_updates, b_rows = [], []
    for i, r in enumerate(sheet.records("바구니"), start=2):
        if r["상태"] != "완료":
            try:
                ms = measure_simple(parse_kst(str(r["판단시각(KST)"])), str(r["종목코드"]).zfill(6), t)
            except Exception as e:
                errs.append(f"{r['바구니ID']}:{e}")
                continue
            v = [ms["base_date"] or "", ms["base"] if ms["base"] is not None else ""]
            for k in ("r", "k", "sp", "xk", "xs"):
                v += [ms[f"{k}{h}"] if ms[f"{k}{h}"] is not None else "" for h in HORIZONS]
            b_updates.append((i, "N", v + [ms["status"], ts]))
            r.update({f"초과K{h}d": ms[f"xk{h}"] for h in HORIZONS})
            r["기준일"] = ms["base_date"]
        b_rows.append(r)
    sheet.update_rows("바구니", b_updates)

    def _f(v):
        return float(v) if v not in ("", None) else None

    by_ver = {}
    for r in done_rows:
        by_ver.setdefault(str(r.get("버전", "")), []).append(r)
    summ = []
    for ver, rs in sorted(by_ver.items()):
        rows, base_rows = [], []
        for r in rs:
            wk = iso_week(r.get("기준일", ""))
            row = {"signal_id": r["신호ID"], "category": r["분류"], "confidence": r["확신도"], "week": wk}
            for h in HORIZONS:
                row[f"s{h}"] = _f(r.get(f"방향보정{h}d"))
            rows.append(row)
            # 기준선: LLM 판단 대신 '판단→기준 구간에 움직인 방향을 그대로 추종'.
            # LLM이 이 단순 규칙을 못 이기면 해석의 부가가치는 없다.
            pre = _f(r.get("판단→기준%"))
            if pre not in (None, 0.0):
                b = {"signal_id": r["신호ID"], "category": "기준선", "confidence": "-", "week": wk}
                for h in HORIZONS:
                    x = _f(r.get(f"초과{h}d%"))
                    b[f"s{h}"] = (1 if pre > 0 else -1) * x if x is not None else None
                base_rows.append(b)
        lines = summarize(rows)
        bl = summarize(base_rows)[0] if base_rows else None
        if bl:
            bl["group"] = "기준선:반응방향추종(비교용)"
            lines.insert(1, bl)
        # 참고 지표(판정 미사용): 단순 KOSPI 대비 초과 × 방향 — 영향종목 / 섹터 바구니
        ref = []
        simp = [{"signal_id": r["신호ID"], "category": "-", "confidence": "-", "week": iso_week(r.get("기준일", "")),
                 **{f"s{h}": ((1 if r["방향"] == "+" else -1) * _f(r.get(f"단순초과K{h}d"))
                              if _f(r.get(f"단순초과K{h}d")) is not None else None) for h in HORIZONS}} for r in rs]
        if simp:
            x = summarize(simp)[0]; x["group"] = "참고:영향종목 KOSPI단순초과"; ref.append(x)
        bk = [{"signal_id": r["신호ID"], "category": "-", "confidence": "-", "week": iso_week(r.get("기준일", "")),
               **{f"s{h}": ((1 if r["방향"] == "+" else -1) * _f(r.get(f"초과K{h}d"))
                            if _f(r.get(f"초과K{h}d")) is not None else None) for h in HORIZONS}}
              for r in b_rows if str(r.get("버전", "")) == ver and r["방향"] in ("+", "-")]
        if bk:
            x = summarize(bk)[0]; x["group"] = "참고:섹터바구니 KOSPI단순초과"; ref.append(x)
        lines[2 if bl else 1:1] = ref  # 전체·기준선 바로 아래
        for line in lines:
            out = [ver, line["group"]]
            for h in HORIZONS:
                st = line[h]
                out += [st["n"], st["mean"] if st["mean"] is not None else "",
                        st["hit"] if st["hit"] is not None else "", st["t"] if st["t"] is not None else ""]
            summ.append(out + [line[5].get("clusters", ""), ts])
    sheet.replace_body("요약", summ)
    _snapshot_returns(sheet, t)
    sheet.append("실행로그", [[ts, "measure", "", "", "", n_upd, "", _redact("; ".join(errs), cfg)[:500]]])
    print(f"[measure] 갱신 {n_upd}행, 오류 {len(errs)}")
    if summ:
        msg = [f"[신호검증 일일요약] {ts}", "1차지표=5d 사건단위 평균 / 적중률 / 주클러스터 t (N, 주수)"]
        shown = 0
        for a in summ:
            if a[1] in ("전체", "기준선:반응방향추종(비교용)") and a[6]:  # N(5d)>0 인 버전만
                msg.append(f"{a[0]} {a[1][:3]}: {a[7]}% / {a[8]}% / t={a[9]} (N={a[6]}, {a[14]}주)")
                shown += 1
        n_wait = sum(1 for r in done_rows if r.get("상태") in ("대기", "진행"))
        if not shown:
            msg.append(f"5d 결과 아직 없음 — 측정 대기 {n_wait}행 (신호 후 5영업일 지나야 집계)")
        ul = _usage_line(cfg, sheet, t)
        if ul:
            msg.append(ul)
        telegram(cfg, "\n".join(msg))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["auto", "collect", "measure"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--mock-llm")
    a = ap.parse_args()
    cfg = load_config()
    sheet = None
    if not a.dry_run:
        from sheets import Sheet
        sheet = Sheet(cfg)
    t = now_kst()
    # 1) 뉴스 수집·LLM 판단(H1). 실패해도 2)로 간다 — 2026-12-18 LLM 크레딧 소진 때 18시 DART·측정까지 같이 멈췄던 결함 수정.
    collect_err = None
    if a.mode in ("auto", "collect"):
        if collect_paused(cfg):
            print("[main] COLLECT_PAUSED → 뉴스 수집·LLM 판단 건너뜀(DART·측정·요약은 그대로)")
        else:
            try:
                run_collect(cfg, sheet, a.mock_llm)
            except Exception as e:
                collect_err = e
                _report_error(cfg, sheet, t, a.mode, e)
    # 2) 18시: DART 신호 → 측정·요약 (LLM 무관, 비용 0)
    try:
        if sheet and (a.mode == "measure" or (a.mode == "auto" and t.hour == cfg["MEASURE_HOUR_KST"])):
            if cfg.get("DART_API_KEY"):
                run_dart(cfg, sheet, t)  # 측정 전에 기록 → 오늘 신호는 다음 거래일 종가부터 측정
            run_measure(cfg, sheet)
    except Exception as e:
        _report_error(cfg, sheet, t, a.mode, e)
        sys.exit(1)
    if collect_err is not None:
        sys.exit(1)


def collect_paused(cfg):
    """COLLECT_PAUSED=1(워크플로 env 또는 CONFIG_JSON): H1 뉴스 수집·LLM 호출만 중단. 비용 0 경로(DART·측정)는 계속."""
    return str(cfg.get("COLLECT_PAUSED", "")).strip().lower() in ("1", "true", "yes", "on")


ALERT_REPEAT_HOURS = 6


def _report_error(cfg, sheet, t, mode, e):
    """오류를 Actions 로그·실행로그·텔레그램에 남긴다. 같은 오류가 이어지면(크레딧 소진 등) 텔레그램은 ALERT_REPEAT_HOURS마다 1번."""
    print(_redact(traceback.format_exc(), cfg))
    msg = _redact(f"{e}", cfg)
    if sheet:
        try:
            sheet.append("실행로그", [[t.strftime("%Y-%m-%d %H:%M"), mode, "", "", "", "", "", msg[:500], ""]])
        except Exception:
            pass
    head = msg[:80]
    if sheet:
        try:
            last = sheet.get_state("last_alert", {}) or {}
            if last.get("head") == head and (t - parse_kst(str(last.get("at")))).total_seconds() < ALERT_REPEAT_HOURS * 3600:
                print("[telegram] 같은 오류 반복 → 알림 생략")
                return
            sheet.set_state("last_alert", {"head": head, "at": t.strftime("%Y-%m-%d %H:%M")})
        except Exception:
            pass
    telegram(cfg, f"[신호검증] 오류 {t:%m-%d %H:%M}: {msg[:300]}\n(같은 오류는 {ALERT_REPEAT_HOURS}시간에 1번만 알립니다)")


if __name__ == "__main__":
    main()
