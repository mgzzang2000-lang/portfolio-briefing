"""[섀도우F] 외국인·기관 순매수(시가총액 대비) 데이터 수집 + 종이매매 신호 기록.

[2026-12-06] 섀도우A~D(전부 장중 추세추종) 1천건+ 재평가 결과 비용 후 전부 마이너스,
1분봉/일봉(2018~ 전종목)으로 논문 기반 가설 5개를 train/test 검증했으나 전부 실패 →
A~D 중단하고 지금까지 한 번도 안 쓴 "수급" 데이터로 방향 전환.
근거: 한국 2020~2024 데이터에서 기관 순매수를 거래대금이 아니라 시가총액으로 나눈
강도가 이후 수익률과 단조 관계라는 연구(arXiv 2512.14134, 출간 전) — 검증 안 된 가설이므로
실거래 아님, 데이터 축적 + 종이매매만 한다.

동작(장 마감 후 하루 1회, 오라클 cron):
  1. KIS 종목마스터에서 코스피·코스닥 보통주 전체 목록
  2. 종목별 현재가(시총·시가·종가·거래대금·경고) + 투자자별 매매(최근 30일 순매수)
  3. FLOW_DIR/F_YYYYMMDD.json 저장 — 투자자 행은 직전 저장일 이후 것만(첫 실행은 30일 전체)
  4. 신호: 최근 5거래일 (외국인+기관 순매수대금) / 시가총액 상위 10종목 → signals.json에
     "다음날 시가 매수, 5거래일 보유 후 시가 매도" 종이매매로 기록(평가는 나중에 따로)

데이터는 git 저장소 밖(FLOW_DIR)에 둔다 — 하루 수천 종목이라 크고, 저장소 git 충돌
이력(dashboard_merge.py 참고) 때문에 watcher의 git 동기화에 끼어들지 않게 하기 위함.
"""
import io
import json
import os
import sys
import time
import zipfile
from datetime import datetime

import requests

import market_calendar
from shadow_scan import KST, get_kis_token, kis_get

FLOW_DIR = os.path.expanduser("~/flow_data")
MASTER_URLS = {
    # KIS 공식 예제의 228/222는 줄바꿈 포함 길이 — splitlines()로 읽으므로 1씩 뺀다
    "KOSPI": ("https://new.real.download.dws.co.kr/common/master/kospi_code.mst.zip", 227),
    "KOSDAQ": ("https://new.real.download.dws.co.kr/common/master/kosdaq_code.mst.zip", 221),
}
LOOKBACK_DAYS = 5
TOP_N = 10
HOLD_DAYS = 5
MCAP_MIN = 1000      # 억원
TV_MIN = 10e8        # 당일 거래대금 10억
CALL_GAP = 0.07      # KIS 초당 호출 제한(EGW00215) 여유 — watcher와 같은 키를 씀


def load_universe():
    """KIS 종목마스터 → [(code, name, market)] 보통주만(그룹코드 ST, 코드 끝자리 0, 스팩 제외)."""
    out = []
    for mkt, (url, tail_len) in MASTER_URLS.items():
        z = zipfile.ZipFile(io.BytesIO(requests.get(url, timeout=30).content))
        for line in z.read(z.namelist()[0]).decode("cp949").splitlines():
            head, tail = line[:-tail_len], line[-tail_len:]
            code, name = head[0:9].strip(), head[21:].strip()
            if tail[0:2] != "ST" or len(code) != 6 or not code.endswith("0") or "스팩" in name:
                continue
            out.append((code, name, mkt))
    return out


def last_saved_date():
    days = sorted(f[2:10] for f in os.listdir(FLOW_DIR) if f.startswith("F_") and f.endswith(".json"))
    return days[-1] if days else "00000000"


def collect(token, today_str):
    since = last_saved_date()
    stocks, fail = {}, 0
    universe = load_universe()
    print(f"[섀도우F] 유니버스 {len(universe)}종목, {since} 이후 투자자 데이터 수집")
    for i, (code, name, mkt) in enumerate(universe):
        p = kis_get(token, "/uapi/domestic-stock/v1/quotations/inquire-price",
                    {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}, "FHKST01010100").get("output") or {}
        time.sleep(CALL_GAP)
        inv = kis_get(token, "/uapi/domestic-stock/v1/quotations/inquire-investor",
                      {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}, "FHKST01010900").get("output") or []
        time.sleep(CALL_GAP)
        if not p or not inv:
            fail += 1
            continue
        rows = [{"d": r["stck_bsop_date"], "c": r["stck_clpr"], "frgn": r["frgn_ntby_tr_pbmn"],
                 "orgn": r["orgn_ntby_tr_pbmn"], "prsn": r["prsn_ntby_tr_pbmn"]}
                for r in inv if r.get("stck_bsop_date", "") > since and r["stck_bsop_date"] <= today_str]
        stocks[code] = {"name": name, "mkt": mkt, "mcap": p.get("hts_avls"), "open": p.get("stck_oprc"),
                        "close": p.get("stck_prpr"), "tv": p.get("acml_tr_pbmn"),
                        "warn": p.get("mrkt_warn_cls_code"), "stat": p.get("iscd_stat_cls_code"), "inv": rows}
        if i % 500 == 0:
            print(f"  {i}/{len(universe)}")
    print(f"[섀도우F] 수집 {len(stocks)}종목, 실패 {fail}")
    return stocks


def build_history():
    """저장된 F_*.json 전부 합쳐 code -> {date: (frgn+orgn 백만원)}"""
    hist = {}
    for f in sorted(os.listdir(FLOW_DIR)):
        if not (f.startswith("F_") and f.endswith(".json")):
            continue
        with open(os.path.join(FLOW_DIR, f), encoding="utf-8") as fp:
            for code, s in json.load(fp)["stocks"].items():
                h = hist.setdefault(code, {})
                for r in s["inv"]:
                    try:
                        h[r["d"]] = float(r["frgn"]) + float(r["orgn"])
                    except (TypeError, ValueError):
                        pass
    return hist


def make_signal(stocks, today_str):
    hist = build_history()
    ranked = []
    for code, s in stocks.items():
        try:
            mcap, tv = float(s["mcap"]), float(s["tv"])
        except (TypeError, ValueError):
            continue
        if mcap < MCAP_MIN or tv < TV_MIN or s.get("warn") not in ("00", None):
            continue
        days = sorted(d for d in hist.get(code, {}) if d <= today_str)[-LOOKBACK_DAYS:]
        if len(days) < LOOKBACK_DAYS or days[-1] != today_str:
            continue
        net = sum(hist[code][d] for d in days)            # 백만원
        ranked.append((net / (mcap * 100) * 100, code))  # 시총(억→백만원) 대비 %
    ranked.sort(reverse=True)
    picks = [{"code": c, "name": stocks[c]["name"], "score_pct": round(sc, 4)} for sc, c in ranked[:TOP_N]]
    path = os.path.join(FLOW_DIR, "signals.json")
    sig = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else []
    sig = [x for x in sig if x["signal_date"] != today_str]
    sig.append({"signal_date": today_str, "rule": f"다음 거래일 시가 매수, {HOLD_DAYS}거래일 보유 후 시가 매도",
                "universe": len(ranked), "picks": picks})
    json.dump(sig, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"[섀도우F] 신호(후보 {len(ranked)}종목 중 상위 {TOP_N}): {[p['name'] for p in picks]}")


def main():
    os.makedirs(FLOW_DIR, exist_ok=True)
    # 인자로 날짜를 주면(최초 백필용) 휴장일 체크 없이 그 날짜를 마지막 거래일로 보고 저장
    today_str = sys.argv[1] if len(sys.argv) > 1 else datetime.now(KST).strftime("%Y%m%d")
    token = get_kis_token()
    if len(sys.argv) == 1 and market_calendar.is_trading_day(token, today_str) is False:
        print(f"[휴장일] {today_str} — 섀도우F 건너뜀")
        return
    stocks = collect(token, today_str)
    if len(stocks) < 1000:  # 대량 실패면 저장하지 않음(다음날 since 기준이 꼬이지 않게)
        print("[경고] 수집 종목 수 비정상 — 저장 안 함")
        sys.exit(1)
    with open(os.path.join(FLOW_DIR, f"F_{today_str}.json"), "w", encoding="utf-8") as f:
        json.dump({"date": today_str, "stocks": stocks}, f, ensure_ascii=False)
    make_signal(stocks, today_str)


if __name__ == "__main__":
    main()
