"""보유 코인 매수/매도 신호 텔레그램 알림 (GitHub Actions에서 실행).

환경변수
  TELEGRAM_TOKEN    텔레그램 봇 토큰 (GitHub Secret)
  TELEGRAM_CHAT_ID  알림 받을 채팅 ID (GitHub Secret, 비어 있으면 봇에게 말 건 채팅으로 ID를 보내 줌)
  COINS             감시 코인 (쉼표 구분, GitHub Secret). 저장소에는 목록을 두지 않음
  TF                봉 단위: 15, 60, 240, D — 쉼표로 여러 개 가능 (예: 60,240)
  MODE              alert(기본, 새 신호만) | summary(전체 현황 요약 1회 발송)
  STATE             이미 보낸 신호 기록 파일 경로
"""
import json, os, sys, time, urllib.request, urllib.parse, urllib.error
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(__file__))
from engine import run  # noqa: E402

KST = timezone(timedelta(hours=9))
TFP = {"15": "minutes/15", "60": "minutes/60", "240": "minutes/240", "D": "days"}
TFN = {"15": "15분봉", "60": "1시간봉", "240": "4시간봉", "D": "일봉"}
SRC = [("업비트", "https://api.upbit.com/v1"), ("빗썸", "https://api.bithumb.com/v1")]
CHART = "https://k64896113-sudo.github.io/upbit-chart1/signal/"
TFS = [t.strip() for t in (os.environ.get("TF", "240") or "240").split(",") if t.strip()]  # 예: "60,240"
TF = TFS[0]
MODE = os.environ.get("MODE", "alert") or "alert"
STATE = os.environ.get("STATE", os.path.join(os.path.dirname(__file__), "state.json"))
TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def http_json(url, data=None, tries=5):
    for t in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"Accept": "application/json", "User-Agent": "signal-alert/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (429, 418) and t < tries - 1:
                time.sleep(1 + t)
                continue
            raise
        except urllib.error.URLError:
            if t < tries - 1:
                time.sleep(2)
                continue
            raise


def candles(market, pages=2):
    last_err = None
    for name, base in SRC:
        try:
            allc, to = [], ""
            for p in range(pages):
                q = {"market": market, "count": 200}
                if to:
                    q["to"] = to
                try:
                    d = http_json(f"{base}/candles/{TFP[TF]}?" + urllib.parse.urlencode(q))
                except Exception:
                    if p == 0:
                        raise
                    break
                time.sleep(0.15)
                if not isinstance(d, list) or not d:
                    break
                allc += d
                to = d[-1]["candle_date_time_utc"] + "Z"
                if len(d) < 200:
                    break
            seen, out = set(), []
            for x in reversed(allc):
                t = x["candle_date_time_utc"]
                if t in seen:
                    continue
                seen.add(t)
                out.append(dict(t=t, o=float(x["opening_price"]), h=float(x["high_price"]), l=float(x["low_price"]),
                                c=float(x["trade_price"]), v=float(x["candle_acc_trade_volume"])))
            out.sort(key=lambda b: b["t"])
            return out, name
        except Exception as e:  # 업비트 실패 시 빗썸으로
            last_err = e
    raise RuntimeError(f"시세 조회 실패: {last_err}")


def fmt(p):
    if p is None:
        return "-"
    if p >= 100:
        return f"{round(p):,}"
    if p >= 1:
        return f"{p:,.2f}".rstrip("0").rstrip(".")
    return f"{p:.4g}"


def pct(x):
    return "-" if x is None else f"{x*100:+.1f}%"


def kst(t):
    """캔들 시작 시각(UTC) → 마감 시각(한국시간)"""
    span = timedelta(days=1) if TF == "D" else timedelta(minutes=int(TF))
    return (datetime.fromisoformat(t).replace(tzinfo=timezone.utc) + span).astimezone(KST).strftime("%m/%d %H:%M")


def tg(method, **params):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    return http_json(url, data=urllib.parse.urlencode(params).encode(), tries=3)


def send(text):
    global CHAT
    if not TOKEN:
        print("[안내] TELEGRAM_TOKEN이 없어 메시지를 출력만 합니다.\n" + text)
        return
    if not CHAT:
        # 채팅 ID를 모르면: 봇에게 말을 건 채팅으로 ID를 알려 주고, 이번 알림도 거기로 보냄
        ups = tg("getUpdates").get("result", [])
        chats = {u.get("message", u.get("my_chat_member", {})).get("chat", {}).get("id") for u in ups} - {None}
        if not chats:
            print("[오류] TELEGRAM_CHAT_ID가 없고, 봇에게 보낸 메시지도 없습니다. 텔레그램에서 봇에게 /start 를 보낸 뒤 다시 실행하세요.")
            return
        for c in chats:
            tg("sendMessage", chat_id=c, text=f"이 채팅의 ID는 {c} 입니다.\nGitHub 저장소 Settings → Secrets and variables → Actions 에서 TELEGRAM_CHAT_ID 로 저장해 주세요.")
        CHAT = str(next(iter(chats)))
    for i in range(0, len(text), 3800):  # 텔레그램 한 메시지 4096자 제한
        tg("sendMessage", chat_id=CHAT, text=text[i:i + 3800], parse_mode="HTML", disable_web_page_preview="true")


def load_coins():
    # 보유 코인 목록은 공개 저장소에 두지 않고 GitHub Secret(COINS)으로만 받음
    raw = os.environ.get("COINS", "").strip()
    if not raw:
        print("[오류] COINS 시크릿이 비어 있습니다. Settings → Secrets and variables → Actions 에 COINS 를 추가하세요.")
        sys.exit(1)
    out = []
    for s in raw.replace("\n", ",").replace(" ", ",").split(","):
        s = s.strip().upper()
        if s:
            out.append(s if s.startswith("KRW-") else "KRW-" + s)
    return list(dict.fromkeys(out))


def main():
    coins = load_coins()
    try:
        names = {m["market"]: m["korean_name"] for m in http_json("https://api.upbit.com/v1/market/all?isDetails=false")}
    except Exception:
        names = {}
    state = {}
    if os.path.exists(STATE):
        try:
            state = json.load(open(STATE, encoding="utf-8"))
        except Exception:
            state = {}
    sent = state.get("sent", {})
    global TF
    for TF in TFS:
        check(coins, names, sent)

    cutoff = datetime.now(timezone.utc) - timedelta(days=10)
    state["sent"] = {k: v for k, v in sent.items() if datetime.fromisoformat(v) > cutoff}
    os.makedirs(os.path.dirname(os.path.abspath(STATE)), exist_ok=True)
    json.dump(state, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def check(coins, names, sent):
    events, rows, fails = [], [], []
    for m in coins:
        if names and m not in names:
            fails.append(f"{m[4:]}(원화마켓 없음)")
            continue
        try:
            B, src = candles(m)
        except Exception as e:
            fails.append(f"{m[4:]}({e})")
            continue
        if len(B) < 130:
            fails.append(f"{m[4:]}(봉 부족)")
            continue
        R = run(B)
        nm = f"{names.get(m, m[4:])}({m[4:]})"
        price = B[-1]["c"]
        # 최근 마감봉 2개 안에서 나온 신호만 알림 (Actions 지연 대비)
        for mk in R["marks"]:
            if mk["i"] < R["last"] - 1:
                continue
            key = f"{TF}|{m}|{mk['type']}|{B[mk['i']]['t']}"
            if key in sent:
                continue
            sent[key] = datetime.now(timezone.utc).isoformat()
            when = kst(B[mk["i"]]["t"])
            if mk["type"] == "B":
                risk = mk["price"] - mk["stop"]
                events.append(f"📈 <b>매수 신호</b> · {nm}\n{TFN[TF]} {when} 마감 · 점수 {mk['s']:+d}\n현재가 {fmt(price)}원\n"
                              f"손절 {fmt(mk['stop'])} ({pct(mk['stop']/price-1)}) · 목표 {fmt(mk['price']+1.5*risk)} / {fmt(mk['price']+3*risk)}")
            else:
                events.append(f"📉 <b>매도 신호</b> · {nm}\n{TFN[TF]} {when} 마감 · {mk['why']}\n현재가 {fmt(price)}원 · 이번 신호 구간 수익 {pct(mk['ret'])}")
            if src != "업비트":
                events[-1] += "\n(업비트 조회 실패로 빗썸 시세 기준)"
        lm = R["marks"][-1] if R["marks"] else None
        state_txt = "보유 구간" if R["pos"] else ("매수 대기" if (R["now"] or 0) >= 50 else "약세" if (R["now"] or 0) <= -30 else "관망")
        rows.append((nm, R["now"], state_txt, lm, R["last"]))

    if MODE == "summary":
        order = {"보유 구간": 0, "매수 대기": 1, "관망": 2, "약세": 3}
        rows.sort(key=lambda r: (order[r[2]], -(r[1] or -999)))
        lines = [f"📊 <b>보유 코인 신호 현황</b> · {TFN[TF]} · {datetime.now(KST).strftime('%m/%d %H:%M')}"]
        for k in order:
            grp = [r for r in rows if r[2] == k]
            if grp:
                lines.append(f"\n<b>{k} {len(grp)}</b>")
                lines += [f"· {r[0]} {r[1]:+d}" if r[1] is not None else f"· {r[0]}" for r in grp]
        if fails:
            lines.append("\n확인 못 함: " + ", ".join(fails))
        lines.append(f'\n<a href="{CHART}">시그널 차트 열기</a>')
        send("\n".join(lines))
    elif events:
        send("\n\n".join(events) + f'\n\n<a href="{CHART}">시그널 차트 열기</a>\n※ 참고용 신호이며 투자 판단은 본인 책임입니다.')
    print(f"[{TFN[TF]}] 검사 {len(coins)}개 · 새 신호 {len(events)}개 · 실패 {len(fails)}개")


if __name__ == "__main__":
    main()
