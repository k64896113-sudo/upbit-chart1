# -*- coding: utf-8 -*-
"""업비트 자동매매 봇 (4시간봉 추세추종, 매수 후 매도만 하는 현물 전용)

  python upbit_autobot.py            메뉴
  python upbit_autobot.py backtest   과거 데이터 검증 (--days 730)
  python upbit_autobot.py paper      모의매매 (기본값, API 키 불필요)
  python upbit_autobot.py status     현재 상태
  python upbit_autobot.py live       실거래 (config.json의 live_enabled가 true일 때만)

같은 폴더에 PAUSE 파일을 만들면 신규 매수만 중단(손절은 계속),
STOP 파일을 만들면 봇이 완전히 종료됩니다(보유분은 그대로 남음).
"""
import argparse
import hashlib
import json
import logging
import os
import socket
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import requests

BASE = Path(__file__).resolve().parent
KST = timezone(timedelta(hours=9))
API = "https://api.upbit.com"
BAR = 240 * 60          # 4시간봉(초)
MIN_ORDER = 5000        # 업비트 원화마켓 최소 주문금액
LIVE_PHRASE = "실거래 시작"

DEFAULTS = {
    "live_enabled": False,
    "markets": ["KRW-BTC", "KRW-ETH", "KRW-XRP", "KRW-SOL"],
    "budget_krw": 500000,
    "order_krw": 100000,
    "max_positions": 4,
    "daily_loss_limit_pct": 3.0,
    "fee_pct": 0.05,
    "slippage_pct": 0.10,
    "breakout_bars": 20,
    "ema_fast": 20,
    "ema_slow": 60,
    "rsi_max": 75,
    "atr_stop": 2.5,
    "atr_trail": 3.5,
    "max_stop_pct": 8.0,
    "poll_seconds": 30,
    "entry_window_min": 30,
}
log = logging.getLogger("bot")


# ───────────────────────── 설정 ─────────────────────────
def load_config(path=BASE / "config.json"):
    cfg = dict(DEFAULTS)
    if Path(path).exists():
        user = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        unknown = set(user) - set(DEFAULTS)
        if unknown:
            raise SystemExit(f"config.json에 모르는 항목이 있습니다: {', '.join(sorted(unknown))}")
        cfg.update(user)
    if not isinstance(cfg["live_enabled"], bool):
        raise SystemExit("live_enabled는 따옴표 없이 true 또는 false로 적어야 합니다.")
    if cfg["order_krw"] < MIN_ORDER * 2:
        raise SystemExit("order_krw는 10,000원 이상이어야 합니다(손절 시 최소 주문금액 미달 방지).")
    if cfg["order_krw"] > cfg["budget_krw"]:
        raise SystemExit("order_krw가 budget_krw보다 클 수 없습니다.")
    if cfg["ema_fast"] >= cfg["ema_slow"]:
        raise SystemExit("ema_fast는 ema_slow보다 작아야 합니다.")
    for k in ("daily_loss_limit_pct", "max_stop_pct", "atr_stop", "atr_trail", "max_positions"):
        if cfg[k] <= 0:
            raise SystemExit(f"{k}는 0보다 커야 합니다.")
    if cfg["poll_seconds"] < 5:
        raise SystemExit("poll_seconds는 5 이상이어야 합니다.")
    if not cfg["markets"] or any(not m.startswith("KRW-") for m in cfg["markets"]):
        raise SystemExit("markets는 KRW-BTC 형식의 원화마켓만 가능합니다.")
    return cfg


def load_keys(path=BASE / "keys.env"):
    keys = {}
    if Path(path).exists():
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                keys[k.strip()] = v.strip().strip("\"'")
    return keys


# ───────────────────────── 업비트 API ─────────────────────────
class ApiError(Exception):
    def __init__(self, status, name, message=""):
        super().__init__(f"HTTP {status} {name} {message}".strip())
        self.status, self.name = status, str(name)


class Unknown(Exception):
    """요청이 서버에 도달했는지 알 수 없는 상태"""


class Upbit:
    def __init__(self, access="", secret=""):
        self.access, self.secret = access, secret
        self.s = requests.Session()
        self.last = 0.0

    @staticmethod
    def query(params):
        return "&".join(f"{k}={v}" for k, v in params.items())

    def _headers(self, params):
        p = {"access_key": self.access, "nonce": str(uuid.uuid4())}
        if params:
            p["query_hash"] = hashlib.sha512(self.query(params).encode()).hexdigest()
            p["query_hash_alg"] = "SHA512"
        return {"Authorization": "Bearer " + jwt.encode(p, self.secret, algorithm="HS512")}

    def _call(self, method, path, params=None, auth=False):
        params = params or {}
        tries = 4 if method == "GET" else 1      # 주문(POST)은 절대 자동 재시도하지 않음
        for n in range(tries):
            wait = 0.13 - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            try:
                r = self.s.request(
                    method, API + path, timeout=10,
                    params=params if method == "GET" else None,
                    json=params if method == "POST" else None,
                    headers=self._headers(params) if auth else None)
            except requests.RequestException as e:
                if n + 1 == tries:
                    raise Unknown(type(e).__name__) from None
                time.sleep(2 ** n)
                continue
            if r.ok:
                try:
                    return r.json()
                except ValueError:
                    raise Unknown("응답 해석 실패") from None
            if r.status_code == 429 or r.status_code >= 500:
                if n + 1 < tries:
                    time.sleep(2 ** n)
                    continue
                if r.status_code >= 500:
                    raise Unknown(f"HTTP {r.status_code}")
            try:
                err = r.json().get("error", {})
            except (ValueError, AttributeError):
                err = {}
            raise ApiError(r.status_code, err.get("name", "?"), err.get("message", ""))

    def candles(self, market, total, with_open=False):
        """오래된 순서로 정렬된 봉. 아직 끝나지 않은 봉은 제외."""
        rows, to = {}, None
        while len(rows) < total + 1:
            p = {"market": market, "count": 200}
            if to:
                p["to"] = to
            page = self._call("GET", "/v1/candles/minutes/240", p)
            before = len(rows)
            for c in page:
                ts = int(datetime.fromisoformat(c["candle_date_time_utc"])
                         .replace(tzinfo=timezone.utc).timestamp())
                rows[ts] = (ts, c["opening_price"], c["high_price"], c["low_price"], c["trade_price"])
            if len(page) < 200 or len(rows) == before:
                break
            to = min(c["candle_date_time_utc"] for c in page) + "Z"
        now = time.time()
        return [rows[t] for t in sorted(rows) if with_open or t + BAR <= now][-total:]

    def prices(self, markets):
        data = self._call("GET", "/v1/ticker", {"markets": ",".join(markets)})
        return {d["market"]: float(d["trade_price"]) for d in data}

    def accounts(self):
        return {a["currency"]: float(a["balance"]) for a in self._call("GET", "/v1/accounts", auth=True)}

    def chance(self, market):
        return self._call("GET", "/v1/orders/chance", {"market": market}, auth=True)

    def order(self, body):
        return self._call("POST", "/v1/orders", body, auth=True)

    def get_order(self, identifier):
        return self._call("GET", "/v1/order", {"identifier": identifier}, auth=True)


# ───────────────────────── 전략 (백테스트와 실전이 같은 코드 사용) ─────────────────────────
def ema(x, n):
    out, k = [], 2 / (n + 1)
    for v in x:
        out.append(v if not out else out[-1] + k * (v - out[-1]))
    return out


def indicators(c, cfg):
    close = [b[4] for b in c]
    fast, slow = ema(close, cfg["ema_fast"]), ema(close, cfg["ema_slow"])
    n, rsi, atr = 14, [50.0] * len(c), [0.0] * len(c)
    up = dn = tr_avg = 0.0
    for i in range(1, len(c)):
        d = close[i] - close[i - 1]
        tr = max(c[i][2] - c[i][3], abs(c[i][2] - close[i - 1]), abs(c[i][3] - close[i - 1]))
        w = min(i, n)
        up += (max(d, 0) - up) / w
        dn += (max(-d, 0) - dn) / w
        tr_avg += (tr - tr_avg) / w
        rsi[i] = 100.0 if dn == 0 and up > 0 else 50.0 if dn == 0 else 100 - 100 / (1 + up / dn)
        atr[i] = tr_avg
    return {"fast": fast, "slow": slow, "rsi": rsi, "atr": atr}


def warmup(cfg):
    return max(cfg["ema_slow"] * 3, cfg["breakout_bars"] + 1, 50)


def entry_signal(c, ind, i, cfg):
    """i번째 봉이 끝난 시점까지의 정보만 사용"""
    if i < warmup(cfg):
        return False
    prev_high = max(b[2] for b in c[i - cfg["breakout_bars"]:i])
    return (c[i][4] > prev_high and ind["fast"][i] > ind["slow"][i]
            and ind["slow"][i] > ind["slow"][i - 1] and ind["rsi"][i] < cfg["rsi_max"])


def exit_signal(c, ind, i, cfg):
    return c[i][4] < ind["slow"][i]


def first_stop(price, atr, cfg):
    return max(price - cfg["atr_stop"] * atr, price * (1 - cfg["max_stop_pct"] / 100))


def trail(pos, close, atr, cfg):
    pos["top"] = max(pos["top"], close)
    pos["stop"] = max(pos["stop"], pos["top"] - cfg["atr_trail"] * atr)


def kst_day(ts):
    return datetime.fromtimestamp(ts, KST).strftime("%Y-%m-%d")


# ───────────────────────── 백테스트 ─────────────────────────
def backtest(data, cfg, begin=0, settle=True):
    """begin: 매매를 시작할 시각, settle=False면 보유분을 청산하지 않고 그대로 돌려줌"""
    fee, slip = cfg["fee_pct"] / 100, cfg["slippage_pct"] / 100
    ind = {m: indicators(c, cfg) for m, c in data.items()}
    idx = {m: {b[0]: i for i, b in enumerate(c)} for m, c in data.items()}
    w = warmup(cfg)
    start = max(begin, max(c[w][0] for c in data.values()))
    times = sorted({b[0] for c in data.values() for b in c if b[0] >= start})
    cash, pos, todo, trades, curve = float(cfg["budget_krw"]), {}, {}, [], []
    last, fees, day, day_eq = {}, 0.0, None, cash

    def equity():
        return cash + sum(p["vol"] * last[m] * (1 - fee) for m, p in pos.items())

    def close_pos(m, px, ts, why):
        nonlocal cash, fees
        p = pos.pop(m)
        gross = p["vol"] * px * (1 - slip)
        cash += gross * (1 - fee)
        fees += gross * fee
        trades.append({"market": m, "buy": p["top0"], "sell": px * (1 - slip), "in": p["ts"], "out": ts, "why": why,
                       "pnl": gross * (1 - fee) - p["cost"]})

    for ts in times:
        d = kst_day(ts)
        if d != day:
            day, day_eq = d, equity() if curve else cash
        for m, c in data.items():
            i = idx[m].get(ts)
            if i is None:
                continue
            _, o, h, l, cl = c[i]
            act = todo.pop(m, None)
            if act == "sell" and m in pos:
                close_pos(m, o, ts, "추세이탈")
            elif act == "buy" and m not in pos and len(pos) < cfg["max_positions"]:
                cost = cfg["order_krw"] * (1 + fee)
                if cash >= cost and equity() > day_eq * (1 - cfg["daily_loss_limit_pct"] / 100):
                    px = o * (1 + slip)
                    cash -= cost
                    fees += cfg["order_krw"] * fee
                    pos[m] = {"vol": cfg["order_krw"] / px, "cost": cost, "ts": ts, "top": px, "top0": px,
                              "stop": first_stop(px, ind[m]["atr"][i - 1], cfg)}
                    last[m] = px
            if m in pos and l <= pos[m]["stop"]:
                close_pos(m, min(o, pos[m]["stop"]), ts, "손절/추적손절")
            last[m] = cl
            if m in pos:
                trail(pos[m], cl, ind[m]["atr"][i], cfg)
                if exit_signal(c, ind[m], i, cfg):
                    todo[m] = "sell"
            elif entry_signal(c, ind[m], i, cfg):
                todo[m] = "buy"
        curve.append((ts, equity()))
    if settle:
        for m in list(pos):
            close_pos(m, last[m], times[-1], "기간종료")
        curve[-1] = (times[-1], cash)
    final = curve[-1][1]

    hold = [0.0] * len(times)
    share = cfg["budget_krw"] / len(data)
    for m, c in data.items():
        px0, px = c[idx[m][start]][1] if start in idx[m] else None, None
        for k, ts in enumerate(times):
            i = idx[m].get(ts)
            if i is not None:
                px = c[i][4]
                px0 = px0 or c[i][1]
            hold[k] += share * (px / px0 if px else 1)

    def mdd(vals):
        top, worst = vals[0], 0.0
        for v in vals:
            top = max(top, v)
            worst = max(worst, 1 - v / top)
        return worst * 100

    eq, b = [v for _, v in curve], cfg["budget_krw"]
    win = [t["pnl"] for t in trades if t["pnl"] > 0]
    lose = [-t["pnl"] for t in trades if t["pnl"] <= 0]
    half = eq[len(eq) // 2]
    return {"start": start, "end": times[-1] + BAR, "final": final, "ret": (final / b - 1) * 100,
            "mdd": mdd([b] + eq), "trades": trades, "win": len(win) / len(trades) * 100 if trades else 0,
            "pf": sum(win) / sum(lose) if lose and sum(lose) else None, "fees": fees,
            "half1": (half / b - 1) * 100, "half2": (final / half - 1) * 100,
            "hold": (hold[-1] / b - 1) * 100, "hold_mdd": mdd([b] + hold),
            "open": pos, "last": last, "cash": cash, "curve": curve}


def run_backtest(cfg, days):
    api, data = Upbit(), {}
    for m in cfg["markets"]:
        print(f"{m} 데이터 받는 중...")
        c = api.candles(m, days * 6 + warmup(cfg))
        if len(c) < warmup(cfg) + 100:
            raise SystemExit(f"{m}: 데이터가 부족합니다({len(c)}봉).")
        data[m] = c
    r = backtest(data, cfg)
    pf = f"{r['pf']:.2f}" if r["pf"] else "-"
    print(f"""
===== 백테스트 결과 (수수료·슬리피지 반영) =====
기간          {kst_day(r['start'])} ~ {kst_day(r['end'])}
최종 금액     {r['final']:,.0f}원 (예산 {cfg['budget_krw']:,}원)
수익률        {r['ret']:+.1f}%   (전반 {r['half1']:+.1f}% / 후반 {r['half2']:+.1f}%)
최대 낙폭     -{r['mdd']:.1f}%
거래 횟수     {len(r['trades'])}회, 승률 {r['win']:.0f}%, 손익비(총이익/총손실) {pf}
낸 수수료     {r['fees']:,.0f}원
비교: 그냥 보유 {r['hold']:+.1f}%, 최대 낙폭 -{r['hold_mdd']:.1f}%
==============================================
과거 성적이며 앞으로의 수익을 보장하지 않습니다.""")
    if len(r["trades"]) < 30:
        print("※ 거래가 30회 미만이라 결과를 신뢰하기 어렵습니다.")
    return r


# ───────────────────────── 실행 엔진 ─────────────────────────
class Bot:
    def __init__(self, cfg, api, live=False, keys=None, folder=BASE):
        self.cfg, self.api, self.live, self.keys = cfg, api, live, keys or {}
        self.folder, self.file = Path(folder), Path(folder) / f"state_{'live' if live else 'paper'}.json"
        self.fee, self.slip = cfg["fee_pct"] / 100, cfg["slippage_pct"] / 100
        self.tag, self.reject_t = "실거래" if live else "모의", 0.0
        self.st = {"cash": float(cfg["budget_krw"]), "budget": cfg["budget_krw"], "pos": {}, "seen": {},
                   "exits": [], "day": "", "day_eq": 0.0, "halted": "", "pending": None, "trades": []}
        if self.file.exists():
            try:
                self.st = json.loads(self.file.read_text(encoding="utf-8"))
            except ValueError:
                raise SystemExit(f"{self.file.name} 파일이 손상되었습니다. 보유 내역을 확인하기 전에는 실행하지 않습니다.")
            diff = cfg["budget_krw"] - self.st["budget"]     # 예산을 바꾸면 현금에 차액 반영
            if diff:
                self.st["cash"] += diff
                self.st["budget"] = cfg["budget_krw"]
                self.st["day"] = ""

    def save(self):
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.file)

    def say(self, msg):
        msg = f"[{self.tag}] {msg}"
        log.info(msg)
        tok, chat = self.keys.get("TELEGRAM_TOKEN"), self.keys.get("TELEGRAM_CHAT_ID")
        if tok and chat:
            try:
                r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                                  json={"chat_id": chat, "text": msg}, timeout=8)
                if not r.ok:
                    log.warning("텔레그램 전송 실패: HTTP %s", r.status_code)
            except requests.RequestException as e:   # 주소에 토큰이 있으므로 종류만 기록
                log.warning("텔레그램 전송 실패: %s", type(e).__name__)

    def equity(self, px):
        return self.st["cash"] + sum(p["vol"] * px[m] * (1 - self.fee) for m, p in self.st["pos"].items())

    # ── 체결 반영 ──
    def booked_buy(self, m, vol, cost, atr):
        px = cost / (1 + self.fee) / vol
        self.st["cash"] -= cost
        self.st["pos"][m] = {"vol": vol, "cost": cost, "px": px, "top": px, "ts": time.time(),
                             "stop": first_stop(px, atr, self.cfg)}
        self.st["pending"] = None
        self.save()
        self.say(f"매수 {m}\n체결가 {px:,.4g}원, 금액 {cost:,.0f}원\n손절선 {self.st['pos'][m]['stop']:,.4g}원")

    def booked_sell(self, m, vol, net, why):
        p = self.st["pos"][m]
        part = min(vol / p["vol"], 1.0)
        pnl = net - p["cost"] * part
        self.st["cash"] += net
        if part >= 0.999:
            del self.st["pos"][m]
            if m in self.st["exits"]:
                self.st["exits"].remove(m)
        else:
            p["vol"] -= vol
            p["cost"] *= 1 - part
        self.st["trades"].append({"t": datetime.now(KST).isoformat(timespec="seconds"),
                                  "m": m, "pnl": round(pnl), "why": why})
        self.st["pending"] = None
        self.save()
        self.say(f"매도 {m} ({why})\n받은 금액 {net:,.0f}원, 손익 {pnl:+,.0f}원")

    # ── 주문 ──
    def buy(self, m, price, atr):
        amount = int(self.cfg["order_krw"])
        if not self.live:
            fill = price * (1 + self.slip)
            return self.booked_buy(m, amount / fill, amount * (1 + self.fee), atr)
        krw = self.api.accounts().get("KRW", 0)
        if krw < amount * (1 + self.fee):
            return self.say(f"{m} 매수 신호가 나왔지만 업비트 원화 잔고가 부족해 건너뜁니다.")
        self.send({"market": m, "side": "bid", "ord_type": "price", "price": str(amount)}, {"atr": atr})

    def sell(self, m, price, why):
        vol = self.st["pos"][m]["vol"]
        if not self.live:
            return self.booked_sell(m, vol, vol * price * (1 - self.slip) * (1 - self.fee), why)
        have = self.api.accounts().get(m.split("-")[1], 0)
        vol = min(vol, have)                     # 봇이 산 수량까지만 매도
        if vol * price < MIN_ORDER:
            p = self.st["pos"].pop(m)
            self.st["cash"] += p["vol"] * price
            if m in self.st["exits"]:
                self.st["exits"].remove(m)
            self.save()
            return self.say(f"{m}: 계좌에 팔 수 있는 수량이 없습니다(직접 매도했거나 다른 미체결 주문에 묶임). 봇 관리에서 제외하니 업비트 앱에서 확인하세요.")
        self.send({"market": m, "side": "ask", "ord_type": "market",
                   "volume": f"{int(vol * 1e8) / 1e8:.8f}"}, {"why": why})

    def send(self, body, extra):
        ident = "autobot-" + uuid.uuid4().hex
        self.st["pending"] = {"id": ident, "t": time.time(), "body": body, "warned": False, **extra}
        self.save()                              # 보내기 전에 기록해야 중복 주문을 막을 수 있음
        try:
            self.api.order({**body, "identifier": ident})
        except ApiError as e:
            self.st["pending"] = None
            self.save()
            self.st["halted"] = f"주문 거부: {e}" if body["side"] == "bid" else self.st["halted"]
            self.save()
            if time.time() - self.reject_t > 600:    # 매도는 매 주기 재시도하되 알림은 10분에 한 번
                self.reject_t = time.time()
                self.say(f"주문이 거부되었습니다: {body['market']} {body['side']} {e}")
            return
        except Unknown as e:
            self.say(f"주문 전송 결과가 불확실합니다({e}). 재주문하지 않고 체결 여부를 조회합니다.")
        for _ in range(5):
            time.sleep(0.5)
            if self.resolve():
                return

    def resolve(self):
        """보낸 주문의 결과 확인. 해결되면 True"""
        p = self.st["pending"]
        if not p:
            return True
        try:
            o = self.api.get_order(p["id"])
        except ApiError as e:
            if e.status == 404 and time.time() - p["t"] > 60:
                self.st["pending"] = None
                self.save()
                self.say(f"{p['body']['market']} 주문은 업비트에 접수되지 않은 것으로 확인했습니다.")
                return True
            return False
        except Unknown:
            return False
        if o.get("state") not in ("done", "cancel"):
            if time.time() - p["t"] > 120 and not p["warned"]:
                p["warned"] = True
                self.save()
                self.say(f"{p['body']['market']} 주문이 2분 넘게 끝나지 않았습니다. 업비트 앱에서 확인하세요.")
            return False
        vol, fee = float(o.get("executed_volume") or 0), float(o.get("paid_fee") or 0)
        funds = sum(float(t["funds"]) for t in o.get("trades", []))
        if vol > 0 and funds <= 0:
            return False                         # 체결 내역이 아직 안 붙음
        m = p["body"]["market"]
        if vol <= 0:
            self.st["pending"] = None
            self.save()
            self.say(f"{m} 주문이 체결 없이 취소되었습니다.")
        elif p["body"]["side"] == "bid":
            self.booked_buy(m, vol, funds + fee, p["atr"])
        else:
            self.booked_sell(m, vol, funds - fee, p["why"])
        return True

    # ── 한 주기 ──
    def tick(self):
        if not self.resolve():
            return
        st, cfg, now = self.st, self.cfg, time.time()
        # 설정에서 뺀 코인도 보유 중이면 끝까지 관리
        markets = list(dict.fromkeys(cfg["markets"] + list(st["pos"])))
        px = self.api.prices(markets)
        eq = self.equity(px)
        if st["day"] != kst_day(now):
            st["day"], st["day_eq"], st["halted"] = kst_day(now), eq, ""
            self.save()

        # 1) 손절이 항상 최우선
        for m in list(st["pos"]):
            if px[m] <= st["pos"][m]["stop"]:
                self.sell(m, px[m], "손절/추적손절")
            elif m in st["exits"]:
                self.sell(m, px[m], "추세이탈")
            if st["pending"]:
                return

        # 2) 하루 손실 한도
        eq = self.equity(px)
        if not st["halted"] and eq <= st["day_eq"] * (1 - cfg["daily_loss_limit_pct"] / 100):
            st["halted"] = "하루 손실 한도 도달"
            self.save()
            self.say(f"하루 손실 한도({cfg['daily_loss_limit_pct']}%)에 도달해 오늘은 신규 매수를 멈춥니다. 손절은 계속 작동합니다.")

        # 3) 새로 끝난 4시간봉이 있을 때만 신호 계산
        done = int(now // BAR) * BAR - BAR
        for m in markets:
            if st["seen"].get(m, 0) >= done or now < done + BAR + 5:
                continue
            c = self.api.candles(m, 400)
            if len(c) <= warmup(cfg):
                st["seen"][m] = done
                continue
            if c[-1][0] < done and now < done + BAR + 120:
                continue                         # 마지막 봉이 아직 안 올라옴
            ind, i = indicators(c, cfg), len(c) - 1
            st["seen"][m] = done
            fresh = c[i][0] == done and now <= done + BAR + cfg["entry_window_min"] * 60
            if m in st["pos"]:
                trail(st["pos"][m], c[i][4], ind["atr"][i], cfg)
                if exit_signal(c, ind, i, cfg):
                    if m not in st["exits"]:
                        st["exits"].append(m)
                    self.save()
                    self.sell(m, px[m], "추세이탈")
            elif (m in cfg["markets"] and fresh and entry_signal(c, ind, i, cfg)):
                why = self.blocked()
                self.save()
                if why:
                    log.info("[%s] %s 매수 신호, 보류: %s", self.tag, m, why)
                else:
                    self.buy(m, px[m], ind["atr"][i])
            self.save()
            if st["pending"]:
                return

    def blocked(self):
        if (self.folder / "PAUSE").exists():
            return "PAUSE 파일 있음"
        if self.st["halted"]:
            return self.st["halted"]
        if len(self.st["pos"]) >= self.cfg["max_positions"]:
            return "최대 보유 종목 수 도달"
        if self.st["cash"] < self.cfg["order_krw"] * (1 + self.fee):
            return "봇 예산 부족"
        return ""

    def run(self):
        self.say(f"봇 시작: {', '.join(self.cfg['markets'])}\n예산 {self.cfg['budget_krw']:,}원, "
                 f"1회 {self.cfg['order_krw']:,}원, 보유 {len(self.st['pos'])}종")
        fails = 0
        while True:
            if (self.folder / "STOP").exists():
                self.say(f"STOP 파일을 확인해 종료합니다. 보유 {len(self.st['pos'])}종은 그대로 남으며 손절도 작동하지 않습니다.")
                return
            try:
                self.tick()
                if fails >= 5:
                    self.say("연결이 복구되었습니다.")
                fails = 0
            except (ApiError, Unknown) as e:
                fails += 1
                log.warning("통신 오류(%d회): %s", fails, e)
                if fails == 5:
                    self.say(f"통신 오류가 계속됩니다: {e}\n이 동안 손절이 작동하지 않습니다.")
                if isinstance(e, ApiError) and e.status in (401, 403, 418):
                    time.sleep(120)
            time.sleep(self.cfg["poll_seconds"])


# ───────────────────────── 명령 ─────────────────────────
def status(cfg):
    shown = False
    for live in (False, True):
        b = Bot(cfg, Upbit(), live)
        if not b.file.exists():
            continue
        shown = True
        px = b.api.prices(list(b.st["pos"])) if b.st["pos"] else {}
        eq = b.equity(px)
        print(f"\n== {b.tag} ==\n평가금액 {eq:,.0f}원 ({(eq / b.st['budget'] - 1) * 100:+.2f}%), "
              f"현금 {b.st['cash']:,.0f}원, 매도 {len(b.st['trades'])}회")
        for m, p in b.st["pos"].items():
            print(f"  {m} 매수 {p['px']:,.4g} / 현재 {px[m]:,.4g} ({(px[m] / p['px'] - 1) * 100:+.1f}%) / 손절 {p['stop']:,.4g}")
        for t in b.st["trades"][-5:]:
            print(f"  {t['t'][:16]} {t['m']} {t['pnl']:+,}원 ({t['why']})")
        if b.st["halted"]:
            print("  신규 매수 중단:", b.st["halted"])
    if not shown:
        print("아직 실행 기록이 없습니다.")


def start(cfg, live):
    keys = load_keys()
    api = Upbit(keys.get("UPBIT_ACCESS_KEY", ""), keys.get("UPBIT_SECRET_KEY", "")) if live else Upbit()
    if live:
        if not cfg["live_enabled"]:
            raise SystemExit("실거래가 꺼져 있습니다(기본값). 모의매매를 충분히 확인한 뒤 config.json의 live_enabled를 true로 바꿔야 합니다.")
        if not api.access or not api.secret:
            raise SystemExit("keys.env에 업비트 키가 없습니다.")
        krw = api.accounts().get("KRW", 0)
        for m in cfg["markets"]:
            real = max(float(api.chance(m)["bid_fee"]), 0) * 100
            if real > cfg["fee_pct"] + 1e-9:
                raise SystemExit(f"{m} 실제 수수료({real}%)가 설정값보다 높습니다. fee_pct를 고치세요.")
        print(f"\n실제 돈으로 주문합니다. 업비트 원화 잔고 {krw:,.0f}원, 봇 예산 {cfg['budget_krw']:,}원, 1회 {cfg['order_krw']:,}원")
        if input(f"계속하려면 '{LIVE_PHRASE}' 라고 입력하세요: ").strip() != LIVE_PHRASE:
            raise SystemExit("취소했습니다.")
    lock = socket.socket()                       # 두 번 실행해 중복 주문하는 것을 방지
    try:
        lock.bind(("127.0.0.1", 47654 + int(live)))
        lock.listen(1)
    except OSError:
        raise SystemExit("이미 실행 중인 봇이 있습니다.")
    try:
        Bot(cfg, api, live, keys).run()
    except KeyboardInterrupt:
        print("\n종료했습니다. 보유분은 그대로 남아 있고 손절은 작동하지 않습니다.")
    finally:
        lock.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%m-%d %H:%M:%S",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(BASE / "bot.log", encoding="utf-8")])
    ap = argparse.ArgumentParser(description="업비트 자동매매 봇")
    ap.add_argument("cmd", nargs="?", choices=["backtest", "paper", "status", "live"])
    ap.add_argument("--days", type=int, default=730)
    a = ap.parse_args()
    cfg, cmd = load_config(), a.cmd
    if not cmd:
        print("1. 백테스트 (과거 데이터 검증)\n2. 모의매매 시작 [기본]\n3. 현재 상태\n4. 실거래")
        pick = input("번호 (그냥 Enter = 모의매매): ").strip() or "2"
        cmd = {"1": "backtest", "2": "paper", "3": "status", "4": "live"}.get(pick)
        if not cmd:
            raise SystemExit("1~4 중에서 입력하세요.")
    try:
        if cmd == "backtest":
            run_backtest(cfg, a.days)
        elif cmd == "status":
            status(cfg)
        else:
            start(cfg, cmd == "live")
    except (ApiError, Unknown) as e:
        raise SystemExit(f"업비트 통신 오류: {e}")


if __name__ == "__main__":
    main()
