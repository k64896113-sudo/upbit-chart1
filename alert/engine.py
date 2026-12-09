"""시그널 차트(signal/index.html)와 같은 지표·신호 엔진의 파이썬 버전."""
import math

FEE = 0.0005


def _smooth(src, p, k):
    out = [None] * len(src)
    prev, s, cnt = None, 0.0, 0
    for i, v in enumerate(src):
        if v is None:
            continue
        if prev is None:
            s += v
            cnt += 1
            if cnt == p:
                prev = s / p
                out[i] = prev
        else:
            prev = v * k + prev * (1 - k)
            out[i] = prev
    return out


def ema(s, p):
    return _smooth(s, p, 2 / (p + 1))


def rma(s, p):
    return _smooth(s, p, 1 / p)


def sma(s, p):
    o = [None] * len(s)
    tot = 0.0
    for i, v in enumerate(s):
        tot += v
        if i >= p:
            tot -= s[i - p]
        if i >= p - 1:
            o[i] = tot / p
    return o


def indicators(B):
    n = len(B)
    c = [b["c"] for b in B]; h = [b["h"] for b in B]; l = [b["l"] for b in B]
    v = [b["v"] for b in B]; o = [b["o"] for b in B]
    L = 200 if n >= 260 else 100
    e20, e50, e200 = ema(c, 20), ema(c, 50), ema(c, L)
    g, ls = [None], [None]
    for i in range(1, n):
        d = c[i] - c[i - 1]
        g.append(max(d, 0)); ls.append(max(-d, 0))
    ag, al = rma(g, 14), rma(ls, 14)
    rsi = [None if x is None or al[i] is None else (100 if al[i] == 0 else 100 - 100 / (1 + x / al[i])) for i, x in enumerate(ag)]
    tr = [None]
    for i in range(1, n):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    atr, atr10 = rma(tr, 14), rma(tr, 10)
    pdm, mdm = [None], [None]
    for i in range(1, n):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm.append(up if up > dn and up > 0 else 0)
        mdm.append(dn if dn > up and dn > 0 else 0)
    trs, ps, ms = rma(tr, 14), rma(pdm, 14), rma(mdm, 14)
    pdi = [None if x is None or not trs[i] else 100 * x / trs[i] for i, x in enumerate(ps)]
    mdi = [None if x is None or not trs[i] else 100 * x / trs[i] for i, x in enumerate(ms)]
    dx = [None if x is None or mdi[i] is None or x + mdi[i] == 0 else 100 * abs(x - mdi[i]) / (x + mdi[i]) for i, x in enumerate(pdi)]
    adx = rma(dx, 14)
    m12, m26 = ema(c, 12), ema(c, 26)
    macd = [None if x is None or m26[i] is None else x - m26[i] for i, x in enumerate(m12)]
    sig = ema(macd, 9)
    hist = [None if x is None or sig[i] is None else x - sig[i] for i, x in enumerate(macd)]
    vavg = sma(v, 20)
    dr = [None] * n
    fu = fl = None
    for i in range(n):
        a = atr10[i]
        if a is None:
            continue
        hl = (h[i] + l[i]) / 2
        ub, lb = hl + 3 * a, hl - 3 * a
        if fu is None:
            fu, fl, dr[i] = ub, lb, 1
            continue
        nfu = ub if (ub < fu or c[i - 1] > fu) else fu
        nfl = lb if (lb > fl or c[i - 1] < fl) else fl
        pd = dr[i - 1] if dr[i - 1] is not None else 1
        dr[i] = (-1 if c[i] < nfl else 1) if pd == 1 else (1 if c[i] > nfu else -1)
        fu, fl = nfu, nfl
    return dict(L=L, c=c, h=h, l=l, v=v, o=o, e20=e20, e50=e50, e200=e200, rsi=rsi, atr=atr,
                adx=adx, pdi=pdi, mdi=mdi, hist=hist, vavg=vavg, dir=dr)


def score_at(I, i):
    if i < 1:
        return None
    need = [I["e200"][i], I["e50"][i], I["e20"][i], I["e20"][i - 1], I["rsi"][i], I["adx"][i],
            I["hist"][i], I["hist"][i - 1], I["dir"][i], I["vavg"][i]]
    if any(x is None for x in need):
        return None
    bull = bear = 0
    def add(w, cond):
        nonlocal bull, bear
        if cond is True: bull += w
        elif cond is False: bear += w
    c = I["c"][i]
    add(15, c > I["e200"][i])
    add(10, I["e50"][i] > I["e200"][i])
    up20 = c > I["e20"][i] and I["e20"][i] > I["e20"][i - 1]
    dn20 = c < I["e20"][i] and I["e20"][i] < I["e20"][i - 1]
    add(5, True if up20 else False if dn20 else None)
    add(15, I["dir"][i] == 1)
    add(10, I["hist"][i] > 0)
    add(5, I["hist"][i] > I["hist"][i - 1])
    r = I["rsi"][i]
    add(10, True if 50 <= r < 70 else False if 30 < r < 50 else None)
    add(15, (I["pdi"][i] > I["mdi"][i]) if I["adx"][i] > 20 else None)
    add(10, (I["c"][i] >= I["o"][i]) if I["v"][i] > 1.5 * I["vavg"][i] else None)
    return math.floor((bull - bear) / 95 * 100 + 0.5)


def run(B):
    n = len(B)
    I = indicators(B)
    score = [score_at(I, i) for i in range(n)]
    marks, pos = [], None
    last = n - 2  # 마지막 봉은 진행 중 → 제외
    def within(i, k, f):
        return any(i - j - 1 >= 0 and f(i - j) for j in range(k))
    def st_up(j): return I["dir"][j] == 1 and I["dir"][j - 1] == -1
    def macd_up(j): return I["hist"][j] is not None and I["hist"][j - 1] is not None and I["hist"][j] > 0 and I["hist"][j - 1] <= 0
    def ema_up(j): return I["e20"][j] is not None and I["e20"][j - 1] is not None and I["c"][j] > I["e20"][j] and I["c"][j - 1] <= I["e20"][j - 1]
    for i in range(1, last + 1):
        s = score[i]
        if s is None:
            continue
        if pos and i >= pos["idx"]:
            ex, why = None, ""
            if I["l"][i] <= pos["stop"]:
                ex, why = min(I["o"][i], pos["stop"]), "stop"
            elif I["dir"][i] == -1 and I["dir"][i - 1] == 1:
                ex, why = I["c"][i], "슈퍼트렌드 하락전환"
            elif s <= -30:
                ex, why = I["c"][i], "점수 약세전환"
            if ex is not None:
                ret = ex * (1 - FEE) / (pos["entry"] * (1 + FEE)) - 1
                if why == "stop":
                    why = "트레일링 익절" if ret > 0 else "손절"
                marks.append(dict(i=i, type="S", ret=ret, why=why, s=s, price=ex))
                pos = None
                continue
            pos["hh"] = max(pos["hh"], I["h"][i])
            pos["stop"] = max(pos["stop"], pos["hh"] - 3 * I["atr"][i])
        elif not pos:
            trig = within(i, 3, st_up) or within(i, 3, macd_up) or within(i, 2, ema_up)
            if s >= 50 and trig and I["adx"][i] >= 18 and I["rsi"][i] < 75:
                entry = I["o"][i + 1]
                stop0 = entry - 2 * I["atr"][i]
                pos = dict(idx=i + 1, sig=i, entry=entry, stop=stop0, stop0=stop0, hh=entry)
                marks.append(dict(i=i, type="B", s=s, price=I["c"][i], stop=stop0, atr=I["atr"][i]))
    return dict(I=I, score=score, marks=marks, pos=pos, last=last, now=score[last] if last >= 0 else None)
