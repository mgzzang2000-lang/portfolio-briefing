"""[섀도우F] 평가 — flow_collect.py가 ~/flow_data에 쌓은 데이터로 (읽기 전용).

1) 십분위 검증: 매 거래일, 최근 5일 (외국인+기관 순매수)/시총 순으로 10그룹 → 이후 5거래일
   종가수익률(비용 미차감) 그룹 평균. 가설이 맞으면 상위 그룹일수록 높아야 한다.
2) 종이매매: signals.json의 각 신호를 다음 거래일 시가 매수 → 5거래일 뒤 시가 매도, 비용 0.29%.
   시가는 매일 수집분(F_*.json의 open)에만 있으므로 백필 기간 신호는 평가 대상 아님.
"""
import json
import os
import statistics as st

from flow_collect import FLOW_DIR, HOLD_DAYS, LOOKBACK_DAYS, MCAP_MIN

COST = 0.29


def load():
    files = sorted(f for f in os.listdir(FLOW_DIR) if f.startswith("F_") and f.endswith(".json"))
    flow, close, opens, mcap = {}, {}, {}, {}
    for f in files:
        d = json.load(open(os.path.join(FLOW_DIR, f), encoding="utf-8"))
        for code, s in d["stocks"].items():
            try:
                mcap[code] = float(s["mcap"])
                opens.setdefault(code, {})[d["date"]] = float(s["open"])
            except (TypeError, ValueError):
                pass
            for r in s["inv"]:
                try:
                    flow.setdefault(code, {})[r["d"]] = float(r["frgn"]) + float(r["orgn"])
                    close.setdefault(code, {})[r["d"]] = float(r["c"])
                except (TypeError, ValueError):
                    pass
    return flow, close, opens, mcap


def deciles(flow, close, mcap):
    dates = sorted({d for h in close.values() for d in h})
    buckets = [[] for _ in range(10)]
    ndays = 0
    for i in range(LOOKBACK_DAYS - 1, len(dates) - HOLD_DAYS):
        d0, d1 = dates[i], dates[i + HOLD_DAYS]
        win = dates[i - LOOKBACK_DAYS + 1:i + 1]
        rows = []
        for code, h in flow.items():
            c = close.get(code, {})
            if mcap.get(code, 0) < MCAP_MIN or not all(x in h for x in win) or d0 not in c or d1 not in c or c[d0] <= 0:
                continue
            score = sum(h[x] for x in win) / (mcap[code] * 100)
            rows.append((score, (c[d1] / c[d0] - 1) * 100))
        if len(rows) < 100:
            continue
        ndays += 1
        rows.sort()
        k = len(rows) / 10
        for b in range(10):
            part = rows[int(b * k):int((b + 1) * k)]
            buckets[b].append(st.mean(r for _, r in part))
    print(f"[십분위] 신호일 {ndays}일 (겹치는 5일 보유라 독립표본 아님 — 방향만 참고)")
    for b, xs in enumerate(buckets):
        if xs:
            print(f"  {b + 1:2d}분위({'순매도 강함' if b == 0 else '순매수 강함' if b == 9 else ''}) 5일수익 평균 {st.mean(xs):+.2f}%")
    if buckets[9] and buckets[0]:
        diff = [a - b for a, b in zip(buckets[9], buckets[0])]
        print(f"  상위-하위 차이 {st.mean(diff):+.2f}%p, 상위가 이긴 날 {sum(x > 0 for x in diff)}/{len(diff)}")


def paper(opens):
    path = os.path.join(FLOW_DIR, "signals.json")
    if not os.path.exists(path):
        return
    trading_days = sorted({d for h in opens.values() for d in h})
    res = []
    for s in json.load(open(path, encoding="utf-8")):
        after = [d for d in trading_days if d > s["signal_date"]]
        if len(after) <= HOLD_DAYS:
            continue
        buy, sell = after[0], after[HOLD_DAYS]
        for p in s["picks"]:
            o = opens.get(p["code"], {})
            if o.get(buy) and o.get(sell):
                res.append((s["signal_date"], (o[sell] / o[buy] - 1) * 100 - COST))
    if not res:
        print("[종이매매] 아직 청산 완료된 신호 없음")
        return
    r = [x for _, x in res]
    print(f"[종이매매] {len(r)}건 ({len({d for d, _ in res})}개 신호일) 평균 {st.mean(r):+.2f}% "
          f"승률 {sum(x > 0 for x in r) / len(r) * 100:.0f}% (비용 {COST}% 차감)")


if __name__ == "__main__":
    flow, close, opens, mcap = load()
    deciles(flow, close, mcap)
    paper(opens)
