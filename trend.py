"""多周期趋势判定引擎（个股 / ETF / 指数 / 板块通用）。

输出：短期、中期、长期三个周期各自的趋势、Weinstein 阶段、ADX 趋势强度、
波段结构、量能、关键价位和相对强弱（对比基准，默认沪深300）。

用法：
    python trend.py 600519
    python trend.py 510300 --type etf
    python trend.py 沪深300
    python trend.py 半导体 --type sector --bench sh000300
    python trend.py --csv mydata.csv --name 自定义    # 离线：用已有 CSV
    python trend.py 中际旭创 --date 2026-01-01      # 历史回看：截至该日收盘的趋势
    加 --json 输出机器可读 JSON
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

# 各周期参数：快线、慢线、慢线斜率回看天数、斜率阈值、收益回看天数、收益阈值
HORIZONS = {
    "短期": dict(fast=5, mid=10, slow=20, slope_n=5, slope_th=0.005, ret_n=10, ret_th=0.03),
    "中期": dict(fast=20, mid=None, slow=60, slope_n=20, slope_th=0.01, ret_n=60, ret_th=0.08),
    "长期": dict(fast=120, mid=None, slow=250, slope_n=20, slope_th=0.005, ret_n=250, ret_th=0.15),
}
LABELS = {4: "强势上升", 3: "上升", 2: "上升", 1: "偏多震荡", 0: "震荡",
          -1: "偏空震荡", -2: "下降", -3: "下降", -4: "强势下降"}


def _f(x, nd=2):
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return None
    return round(float(x), nd)


# ---------------------------------------------------------------- 指标
def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    c, h, l = df["close"], df["high"], df["low"]
    for n in (5, 10, 20, 60, 120, 250):
        df[f"MA{n}"] = c.rolling(n).mean()
    ema12, ema26 = c.ewm(span=12, adjust=False).mean(), c.ewm(span=26, adjust=False).mean()
    df["DIF"] = ema12 - ema26
    df["DEA"] = df["DIF"].ewm(span=9, adjust=False).mean()
    df["MACD"] = 2 * (df["DIF"] - df["DEA"])
    # ADX(14)，Wilder 平滑
    prev_c = c.shift()
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    up, dn = h.diff(), -l.diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    ndm = np.where((dn > up) & (dn > 0), dn, 0.0)
    a = 1 / 14
    atr = tr.ewm(alpha=a, adjust=False).mean()
    pdi = 100 * pd.Series(pdm, index=df.index).ewm(alpha=a, adjust=False).mean() / atr
    ndi = 100 * pd.Series(ndm, index=df.index).ewm(alpha=a, adjust=False).mean() / atr
    dx = 100 * (pdi - ndi).abs() / (pdi + ndi).replace(0, np.nan)
    df["ATR"], df["PDI"], df["NDI"] = atr, pdi, ndi
    df["ADX"] = dx.ewm(alpha=a, adjust=False).mean()
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    df["RSI"] = 100 - 100 / (1 + gain / loss.replace(0, np.nan))
    return df


# ---------------------------------------------------------------- 各周期打分
def horizon_trend(df: pd.DataFrame, p: dict) -> dict:
    """在 -4..+4 打分：价格 vs 慢线、快线 vs 慢线、慢线斜率、区间涨跌幅。"""
    last = df.iloc[-1]
    fast, slow = last[f"MA{p['fast']}"], last[f"MA{p['slow']}"]
    if pd.isna(slow) or len(df) <= p["slope_n"]:
        return {"趋势": "数据不足", "得分": None}
    close = last["close"]
    slow_prev = df[f"MA{p['slow']}"].iloc[-1 - p["slope_n"]]
    slope = slow / slow_prev - 1 if slow_prev and not pd.isna(slow_prev) else 0.0
    ret_n = min(p["ret_n"], len(df) - 1)
    ret = close / df["close"].iloc[-1 - ret_n] - 1
    s = 0
    s += 1 if close > slow else -1
    s += 1 if fast > slow else -1
    s += 1 if slope > p["slope_th"] else (-1 if slope < -p["slope_th"] else 0)
    s += 1 if ret > p["ret_th"] else (-1 if ret < -p["ret_th"] else 0)
    out = {"趋势": LABELS[s], "得分": s,
           f"MA{p['fast']}": _f(fast), f"MA{p['slow']}": _f(slow),
           f"MA{p['slow']}斜率%": _f(slope * 100), f"{ret_n}日涨跌%": _f(ret * 100)}
    if p.get("mid"):  # 短期额外看 MA5/10/20 排列
        m5, m10, m20 = last["MA5"], last["MA10"], last["MA20"]
        out["均线排列"] = ("多头排列" if m5 > m10 > m20 else "空头排列" if m5 < m10 < m20 else "均线交织")
        out["乖离MA20%"] = _f((close / m20 - 1) * 100)
    return out


def weinstein_stage(df: pd.DataFrame) -> dict:
    """周线 30 周均线四阶段：1 筑底、2 上升、3 做顶、4 下降。"""
    w = df.set_index("date")["close"].resample("W-FRI").last().dropna()
    if len(w) < 34:
        return {"阶段": "数据不足"}
    ma = w.rolling(30).mean()
    slope = ma.iloc[-1] / ma.iloc[-5] - 1  # 近 4 周
    above = w.iloc[-1] > ma.iloc[-1]
    prior = w.iloc[-1] / w.iloc[-27] - 1 if len(w) > 27 else 0  # 近半年涨跌
    flat = abs(slope) < 0.01
    if not flat and slope > 0:
        st, desc = (2, "第2阶段·上升期") if above else (2, "第2阶段·上升期（跌破30周线，警惕转入第3阶段）")
    elif not flat and slope < 0:
        st, desc = (4, "第4阶段·下降期") if not above else (4, "第4阶段·下降期（反弹至30周线上方，观察能否企稳）")
    else:
        st, desc = (3, "第3阶段·高位横盘/做顶") if prior > 0.05 else (1, "第1阶段·低位横盘/筑底")
        if st == 1 and above:
            desc += "（站上30周线，留意突破进入第2阶段）"
    return {"阶段": st, "描述": desc, "30周均线": _f(ma.iloc[-1]), "30周线4周斜率%": _f(slope * 100)}


def swing_structure(df: pd.DataFrame, k: int = 5, lookback: int = 120) -> dict:
    """用左右各 k 根 K 线确认的波段高低点判断 HH/HL 结构。"""
    d = df.tail(lookback).reset_index(drop=True)
    hs, ls = [], []
    for i in range(k, len(d) - k):
        win = d.iloc[i - k:i + k + 1]
        if d.at[i, "high"] == win["high"].max():
            hs.append(float(d.at[i, "high"]))
        if d.at[i, "low"] == win["low"].min():
            ls.append(float(d.at[i, "low"]))
    if len(hs) < 2 or len(ls) < 2:
        return {"结构": "波段点不足"}
    hh, hl = hs[-1] > hs[-2], ls[-1] > ls[-2]
    s = ("高点抬高+低点抬高（上升结构）" if hh and hl else
         "高点降低+低点降低（下降结构）" if not hh and not hl else
         "高点降低+低点抬高（收敛三角）" if not hh and hl else "高点抬高+低点降低（扩散震荡）")
    return {"结构": s, "最近两个波段高点": [_f(x) for x in hs[-2:]], "最近两个波段低点": [_f(x) for x in ls[-2:]]}


def volume_state(df: pd.DataFrame) -> dict:
    v = df["volume"]
    if v.isna().all() or len(df) < 60:
        return {}
    r = v.tail(20).mean() / v.tail(60).mean()
    d = df.tail(20)
    upv = d.loc[d["close"] > d["close"].shift(), "volume"].mean()
    dnv = d.loc[d["close"] < d["close"].shift(), "volume"].mean()
    ud = upv / dnv if dnv and not pd.isna(dnv) else None
    return {"20日/60日均量比": _f(r), "近20日上涨日/下跌日均量比": _f(ud),
            "量能": "放量" if r > 1.3 else "缩量" if r < 0.75 else "平量",
            "量价配合": (None if ud is None else "涨时放量跌时缩量（健康）" if ud > 1.2
                     else "跌时放量（资金流出）" if ud < 0.8 else "中性")}


def relative_strength(df: pd.DataFrame, bench: pd.DataFrame) -> dict:
    m = df[["date", "close"]].merge(bench[["date", "close"]], on="date", suffixes=("", "_b"))
    if len(m) < 25:
        return {}
    out = {}
    for n in (20, 60, 120):
        if len(m) > n:
            r = m["close"].iloc[-1] / m["close"].iloc[-1 - n] - 1
            rb = m["close_b"].iloc[-1] / m["close_b"].iloc[-1 - n] - 1
            out[f"{n}日超额%"] = _f((r - rb) * 100)
    rs = m["close"] / m["close_b"]
    rs_ma = rs.rolling(20).mean()
    if len(rs) > 25 and not pd.isna(rs_ma.iloc[-6]):
        rising = rs_ma.iloc[-1] > rs_ma.iloc[-6]
        out["相对强弱线"] = "向上（跑赢基准）" if rising and rs.iloc[-1] > rs_ma.iloc[-1] else \
            "向下（跑输基准）" if not rising and rs.iloc[-1] < rs_ma.iloc[-1] else "走平"
    return out


def overall(h: dict, adx: float) -> str:
    s = [h[k]["得分"] for k in ("短期", "中期", "长期") if h[k].get("得分") is not None]
    if not s:
        return "数据不足"
    short, mid = h["短期"].get("得分"), h["中期"].get("得分")
    long_ = h["长期"].get("得分")
    base = mid if long_ is None else (mid * 0.5 + long_ * 0.5)
    if adx is not None and adx < 20 and abs(mid) <= 2:
        core = "区间震荡（ADX<20，缺乏方向）"
    elif base >= 2.5:
        core = "上升趋势"
    elif base >= 1:
        core = "偏多（上升趋势初期或震荡偏强）"
    elif base <= -2.5:
        core = "下降趋势"
    elif base <= -1:
        core = "偏空（下降趋势初期或震荡偏弱）"
    else:
        core = "震荡"
    if short is not None:
        if base >= 1 and short <= -2:
            core += "，短期回调中（观察能否守住MA60/前低）"
        elif base <= -1 and short >= 2:
            core += "，短期反弹中（观察能否站稳MA60）"
        elif abs(base) < 1 and abs(short) >= 3:
            core += "，短期" + ("走强" if short > 0 else "走弱")
    return core


def analyze(df: pd.DataFrame, bench: pd.DataFrame | None = None) -> dict:
    if len(df) < 60:
        raise ValueError(f"数据只有 {len(df)} 行，至少需要 60 个交易日（长期判断需 250+）")
    d = add_indicators(df)
    last = d.iloc[-1]
    hz = {k: horizon_trend(d, p) for k, p in HORIZONS.items()}
    adx = _f(last["ADX"], 1)
    strength = ("无明显趋势" if adx < 20 else "趋势形成中" if adx < 25 else
                "趋势明确" if adx < 40 else "强趋势（注意过热或衰竭）")
    hi250 = d["high"].tail(250).max()
    lo250 = d["low"].tail(250).min()
    res = {
        "最新日期": str(last["date"].date()), "收盘": _f(last["close"], 3),
        "综合判断": overall(hz, adx),
        "周期趋势": hz,
        "Weinstein阶段": weinstein_stage(d),
        "趋势强度": {"ADX": adx, "+DI": _f(last["PDI"], 1), "-DI": _f(last["NDI"], 1),
                 "解读": strength + ("，多方主导" if last["PDI"] > last["NDI"] else "，空方主导")},
        "波段结构": swing_structure(d),
        "MACD": {"DIF": _f(last["DIF"], 3), "DEA": _f(last["DEA"], 3),
                 "状态": ("零轴上多头" if last["DIF"] > last["DEA"] > 0 else
                        "零轴下空头" if last["DIF"] < last["DEA"] < 0 else
                        "零轴下金叉（反弹）" if last["DIF"] > last["DEA"] else "零轴上死叉（回调）")},
        "RSI14": _f(last["RSI"], 1),
        "量能": volume_state(d),
        "关键价位": {"MA20": _f(last["MA20"], 3), "MA60": _f(last["MA60"], 3),
                 "MA250": _f(last["MA250"], 3), "60日高": _f(d["high"].tail(60).max(), 3),
                 "60日低": _f(d["low"].tail(60).min(), 3),
                 "距250日高点%": _f((last["close"] / hi250 - 1) * 100),
                 "距250日低点%": _f((last["close"] / lo250 - 1) * 100),
                 "ATR占比%": _f(last["ATR"] / last["close"] * 100)},
        "数据行数": len(d),
    }
    if bench is not None:
        res["相对强弱"] = relative_strength(d, bench)
    return res


def format_text(info: dict, r: dict) -> str:
    L = [f"## {info.get('name') or info.get('symbol')}（{info.get('symbol')}，{info.get('kind')}）"
         f"  {r['最新日期']} 收盘 {r['收盘']}",
         f"**综合判断：{r['综合判断']}**", ""]
    if r.get("回看日期"):
        L.insert(1, f"（历史回看：截至 {r['回看日期']}。{r.get('回看说明', '')}"
                    "价格为前复权，可能与当日行情软件显示的不同，但不影响趋势判断。）")
    for k, v in r["周期趋势"].items():
        extra = "，".join(f"{a}={b}" for a, b in v.items() if a not in ("趋势", "得分"))
        L.append(f"- {k}：{v['趋势']}（得分 {v.get('得分')}）{extra}")
    ws = r["Weinstein阶段"]
    L.append(f"- 周线阶段：{ws.get('描述', ws.get('阶段'))}")
    L.append(f"- 趋势强度：ADX={r['趋势强度']['ADX']}，{r['趋势强度']['解读']}")
    L.append(f"- 波段结构：{r['波段结构'].get('结构')}")
    L.append(f"- MACD：{r['MACD']['状态']}；RSI14={r['RSI14']}")
    if r["量能"]:
        L.append(f"- 量能：{r['量能']['量能']}，{r['量能']['量价配合']}")
    if r.get("相对强弱"):
        L.append("- 相对强弱：" + "，".join(f"{a}={b}" for a, b in r["相对强弱"].items()))
    L.append("- 关键价位：" + "，".join(f"{a}={b}" for a, b in r["关键价位"].items()))
    return "\n".join(L)


def cut_to(df: pd.DataFrame, end) -> pd.DataFrame:
    """截取到 end（含）为止，用于历史回看。"""
    return df if end is None else df[df["date"] <= pd.Timestamp(end)].reset_index(drop=True)


def main():
    from fetch import get_history, load_csv, parse_date, resolve
    p = argparse.ArgumentParser(description="A 股多周期趋势判断")
    p.add_argument("query", nargs="?")
    p.add_argument("--type", choices=["stock", "etf", "index", "sector", "concept"])
    p.add_argument("--date", help="历史回看的截止日期，如 2026-01-01；遇非交易日取之前最近一个交易日")
    p.add_argument("--csv", help="离线 CSV（需含 date/open/high/low/close/volume 或对应中文列）")
    p.add_argument("--name", default="")
    p.add_argument("--bench", default="sh000300", help="相对强弱基准，默认沪深300；none 关闭")
    p.add_argument("--bench-csv")
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    end = parse_date(a.date)
    if a.csv:
        info = {"kind": a.type or "csv", "symbol": a.query or Path(a.csv).stem, "name": a.name}
        df = cut_to(load_csv(a.csv), end)
    else:
        if not a.query:
            p.error("需要标的代码/名称或 --csv")
        info = resolve(a.query, a.type)
        df = get_history(info, end_date=end)
        info["source"] = df.attrs.get("source")
    bench = None
    if a.bench_csv:
        bench = cut_to(load_csv(a.bench_csv), end)
    elif a.bench.lower() != "none" and not a.csv and info.get("symbol") != a.bench:
        try:
            bench = get_history(resolve(a.bench, "index"), end_date=end)
        except Exception as e:  # noqa
            print(f"[bench] 基准获取失败，跳过相对强弱：{e}"[:200], file=sys.stderr)
    r = analyze(df, bench)
    if end is not None:
        r["回看日期"] = str(end)
        if r["最新日期"] != str(end):
            r["回看说明"] = f"{end} 不是交易日（或当日停牌），按之前最近交易日 {r['最新日期']} 收盘计算。"
    if a.json:
        print(json.dumps({"标的": info, **r}, ensure_ascii=False, indent=1, default=str))
    else:
        print(format_text(info, r))


if __name__ == "__main__":
    main()
