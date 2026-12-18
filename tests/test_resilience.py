# -*- coding: utf-8 -*-
"""오프라인 점검(네트워크 없음): 2026-12-18 크레딧 소진 사고 재발 방지 — ① LLM 수집 실패/일시정지에도 18시 DART·측정 실행
② DART 따라잡기(최근 3일, 신호시각 = 그날 18:00, 신호시점가 비움, 월 dedupe) ③ 같은 오류 텔레그램 6시간 1회.
실행: python tests/test_resilience.py"""
import json, sys
from pathlib import Path
from datetime import datetime, timedelta
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main, sheets
from config import KST


class FakeSheet(sheets.Sheet):
    def __init__(s):
        s.t = {k: [list(v)] for k, v in sheets.TABS.items()}
    def append(s, tab, rows): s.t[tab] += [list(r) for r in rows]
    def records(s, tab):
        h = s.t[tab][0]; return [dict(zip(h, r + [""] * (len(h) - len(r)))) for r in s.t[tab][1:]]
    def update_rows(s, tab, ups): pass
    def replace_body(s, tab, rows): s.t[tab] = [s.t[tab][0]] + [list(r) for r in rows]
    def get_state(s, k, default=None):
        for r in s.t["_state"][1:]:
            if r[0] == k: return json.loads(r[1])
        return default
    def set_state(s, k, v):
        s.t["_state"] = [s.t["_state"][0]] + [r for r in s.t["_state"][1:] if r[0] != k] + [[k, json.dumps(v)]]


calls = []
main.telegram = lambda cfg, text: calls.append(text)          # 네트워크 차단
main._Snap = lambda: type("S", (), {"get": lambda self, sym: ("", "")})()  # 가격 스냅샷 차단
cfg = {"DART_API_KEY": "x", "MEASURE_HOUR_KST": 18, "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}

# ── ② DART 따라잡기 ──────────────────────────────────────────────
import dart
t = datetime(2026, 12, 18, 18, 7, tzinfo=KST)  # 금요일 18:07
by_day = {"20261216": [{"code": "000001", "corp": "A사", "kind": "BUYBACK", "direction": "+", "rcept_no": "1", "dt": "20261216", "report": "자기주식취득결정"}],
          "20261217": [],
          "20261218": [{"code": "000002", "corp": "B사", "kind": "RIGHTS", "direction": "-", "rcept_no": "2", "dt": "20261218", "report": "유상증자결정"},
                       {"code": "000001", "corp": "A사", "kind": "BUYBACK", "direction": "+", "rcept_no": "3", "dt": "20261218", "report": "자기주식취득결정"}]}
dart.fetch_events = lambda cfg, d: by_day[d]
fs = FakeSheet()
n = main.run_dart(cfg, fs, t)
sig = fs.records("신호로그"); meas = fs.records("측정"); log = fs.records("실행로그")
assert n == 2 and len(sig) == 2, (n, sig)                                   # A사 BUYBACK 은 같은 달 dedupe → 1건만
assert sig[0]["판단시각(KST)"] == "2026-12-16 18:00" and sig[0]["신호ID"].startswith("D261216-buyb"), sig[0]
assert sig[1]["판단시각(KST)"] == "2026-12-18 18:07" and sig[1]["신호ID"].startswith("D261218-righ"), sig[1]
assert meas[0]["신호시점가"] == "" and meas[0]["갱신시각"] == "2026-12-18 18:07", meas[0]  # 따라잡기: 시점가 비움
assert log[-1]["모드"] == "dart" and log[-1]["수집뉴스"] == "공시 3(따라잡기 1)", log[-1]
n2 = main.run_dart(cfg, fs, t)                                              # 재실행 → 전부 dedupe
assert n2 == 0 and len(fs.records("신호로그")) == 2
def boom(cfg, d): raise RuntimeError("DART down")
dart.fetch_events = boom
fs2 = FakeSheet(); assert main.run_dart(cfg, fs2, t) == 0 and "DART down" in fs2.records("실행로그")[-1]["오류"]
print("DART 따라잡기 OK")

# ── ① 수집 실패/일시정지에도 18시 DART·측정 실행 ───────────────────
ran = []
main.run_collect = lambda cfg, sheet, mock=None: (_ for _ in ()).throw(RuntimeError("anthropic HTTP 400: credit balance is too low"))
main.run_dart = lambda cfg, sheet, t: ran.append("dart")
main.run_measure = lambda cfg, sheet: ran.append("measure")
main.load_config = lambda: cfg
main.now_kst = lambda: t
import sheets as _sh; _sh.Sheet = lambda cfg: FakeSheet()
sys.argv = ["main.py", "auto"]
try:
    main.main(); code = 0
except SystemExit as e:
    code = e.code
assert code == 1 and ran == ["dart", "measure"], (code, ran)                # 수집 실패해도 DART·측정은 돌고, 종료코드 1
assert len(calls) == 1 and "credit balance" in calls[0], calls
print("수집 실패 → DART·측정 실행 OK")

ran.clear(); calls.clear()
cfg["COLLECT_PAUSED"] = "1"
try:
    main.main(); code = 0
except SystemExit as e:
    code = e.code
assert code == 0 and ran == ["dart", "measure"] and calls == [], (code, ran, calls)  # 일시정지: 수집만 건너뜀, 오류 없음
print("COLLECT_PAUSED OK")

# ── ③ 같은 오류 텔레그램 6시간 1회 ───────────────────────────────
fs3 = FakeSheet(); calls.clear()
try:
    raise RuntimeError("anthropic HTTP 400: credit balance is too low")
except RuntimeError as e:
    main._report_error(cfg, fs3, t, "auto", e)                              # 1회차 → 알림
    main._report_error(cfg, fs3, t + timedelta(hours=1), "auto", e)         # 1시간 뒤 같은 오류 → 생략
    main._report_error(cfg, fs3, t + timedelta(hours=7), "auto", e)         # 7시간 뒤 → 다시 알림
    main._report_error(cfg, fs3, t + timedelta(hours=7), "auto", RuntimeError("다른 오류"))  # 다른 오류 → 알림
assert len(calls) == 3, calls
assert len(fs3.records("실행로그")) == 4                                      # 실행로그에는 전부 남음
print("오류 알림 dedupe OK")
print("ALL OK")
