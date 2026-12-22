# -*- coding: utf-8 -*-
"""휴대폰용 모의매매. GitHub Actions가 매시간 실행합니다.
시작일부터 지금까지의 봉으로 매매를 다시 계산하므로 실행이 몇 번 빠져도 결과가 같습니다.
실제 주문 기능과 API 키는 사용하지 않습니다."""
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

import engine_bot as e

HERE = Path(__file__).resolve().parent
PAGE = "https://k64896113-sudo.github.io/upbit-chart1/autobot/"


def money(x):
    return f"{x:,.0f}" if x >= 100 else f"{x:,.4g}"


def telegram(text):
    tok, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return True
    try:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          json={"chat_id": chat, "text": text}, timeout=10)
        if not r.ok:
            print("텔레그램 전송 실패: HTTP", r.status_code)
        return r.ok
    except requests.RequestException as x:      # 주소에 토큰이 있으므로 종류만 출력
        print("텔레그램 전송 실패:", type(x).__name__)
        return False


def compute(raw, data, now):
    cfg = {**e.DEFAULTS, **{k: v for k, v in raw.items() if k in e.DEFAULTS}}
    begin = int(datetime.fromisoformat(raw["start"]).timestamp())
    r = e.backtest(data, cfg, begin, settle=False)
    b = e.backtest({m: [x for x in c if x[0] + e.BAR <= now] for m, c in data.items()}, cfg)
    pos = [{"m": m, "ts": p["ts"], "buy": p["top0"], "now": r["last"][m], "stop": p["stop"],
            "pnl": p["vol"] * r["last"][m] * (1 - cfg["fee_pct"] / 100) - p["cost"]}
           for m, p in r["open"].items()]
    trades = [{"m": t["market"], "in": t["in"], "out": t["out"], "buy": t["buy"], "sell": t["sell"],
               "why": t["why"], "pnl": t["pnl"]} for t in r["trades"]]
    step = max(1, len(b["curve"]) // 150)
    return {"updated": int(now), "start": begin, "budget": cfg["budget_krw"], "order": cfg["order_krw"],
            "markets": cfg["markets"], "equity": r["final"], "cash": r["cash"], "ret": r["ret"],
            "mdd": r["mdd"], "hold": r["hold"], "pos": pos, "trades": trades,
            "curve": [round(v) for _, v in r["curve"]][-1000:],
            "bt": {**{k: b[k] for k in ("start", "end", "ret", "mdd", "win", "pf", "half1", "half2",
                                        "hold", "hold_mdd")},
                   "n": len(b["trades"]), "curve": [round(v) for _, v in b["curve"]][::step]}}


def events(d):
    out = []
    for t in d["trades"]:
        out.append((t["in"], f"B|{t['m']}|{t['in']}", f"매수 {t['m'][4:]}\n체결가 {money(t['buy'])}원"))
        out.append((t["out"], f"S|{t['m']}|{t['in']}",
                    f"매도 {t['m'][4:]} ({t['why']})\n체결가 {money(t['sell'])}원, 손익 {t['pnl']:+,.0f}원"))
    for p in d["pos"]:
        out.append((p["ts"], f"B|{p['m']}|{p['ts']}",
                    f"매수 {p['m'][4:]}\n체결가 {money(p['buy'])}원, 손절선 {money(p['stop'])}원"))
    return sorted(out)


def notify(d, old):
    if old is None:
        telegram(f"[모의] 자동매매를 시작했습니다.\n{PAGE}")
        return [k for _, k, _ in events(d)]
    sent = set(old.get("sent", []))
    for _, key, text in events(d):
        if key not in sent and telegram(f"[모의] {text}\n평가금액 {d['equity']:,.0f}원 ({d['ret']:+.1f}%)"):
            sent.add(key)
    return sorted(sent)


def main(out):
    raw = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    out, api, data = Path(out), e.Upbit(), {}
    old = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
    for m in raw["markets"]:
        data[m] = api.candles(m, raw["backtest_days"] * 6 + 200, with_open=True)
        print(m, len(data[m]), "봉")
    d = compute(raw, data, time.time())
    d["sent"] = notify(d, old)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    print(f"평가금액 {d['equity']:,.0f}원, 보유 {len(d['pos'])}, 매도 {len(d['trades'])}")


if __name__ == "__main__":
    main(sys.argv[1])
