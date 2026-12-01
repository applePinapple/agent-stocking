"""全市场行业位置扫描：东财全部行业板块 + 8 个主要指数。

在 a-share-trend 三周期评分之上补充"位置"维度（当日涨幅、距年内高点回撤、距均线、30 周线），
按申万一级行业分档，统计市场宽度，找出领涨松动 / 逆势 / 修复领先的板块，并说明持仓所在行业。

用法（从任意目录运行均可，脚本会自动找项目根目录里的 fetch.py / trend.py / market.py）：
    python sector_position.py                       # 最近交易日
    python sector_position.py --date 2026-11-27     # 历史回看（无涨跌家数快照）
    python sector_position.py --holdings 002463,600519
    python sector_position.py --holdings none --no-save --no-breadth
    python sector_position.py --source ths          # 直接用同花顺备用源

东财 push2 限流时（板块列表拿不到、或连续多个板块失败），默认自动改用同花顺 90 个行业：
历史和当日K线走 d.10jqka.com.cn，行业代码读同目录的 ths_industry_codes.json，
这样不依赖容易被封的 q.10jqka.com.cn 页面。此时按同花顺行业整体分档，不是申万一级口径。
指数日线在收盘后一段时间内常缺当日K线，脚本会用腾讯实时行情补上（核对前收）并回写缓存。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

os.environ.setdefault("TQDM_DISABLE", "1")  # 关掉 akshare 的进度条
for _s in (sys.stdout, sys.stderr):  # Windows 控制台默认 GBK，统一成 UTF-8
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:  # noqa
        pass

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

L1 = ["银行", "非银金融", "电子", "计算机", "传媒", "通信", "医药生物", "食品饮料", "家用电器", "汽车",
      "机械设备", "电力设备", "国防军工", "有色金属", "基础化工", "钢铁", "煤炭", "石油石化", "建筑材料",
      "建筑装饰", "房地产", "交通运输", "公用事业", "环保", "农林牧渔", "商贸零售", "社会服务", "美容护理",
      "纺织服饰", "轻工制造", "综合"]
TIERS = {"A": "上升趋势", "B": "震荡/转折", "C": "下降·高位回撤（前期涨幅仍在）",
         "D": "下降·跌幅较浅", "E": "下降·跌幅较深"}
DAYS = 800  # 与 fetch.get_history 默认一致，决定缓存文件名
THS_CODES_FILE = Path(__file__).with_name("ths_industry_codes.json")
THS_DAYS = 550  # 同花顺按年取数，约 370 根日K，够 MA250 / 250 日指标
EM_ABORT_AFTER = 15  # auto 模式下连续这么多个板块（未缓存的）失败，判定东财不可用
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/120.0 Safari/537.36")
fetch = trend = market = None  # 运行时从项目根目录导入


class EMUnavailable(Exception):
    """东财行情接口不可用（通常是 push2 限流）。"""


# ---------------------------------------------------------------- 环境
def find_project(arg: str | None) -> Path:
    cands = [arg, os.environ.get("A_SHARE_TREND_DIR"), os.getcwd(), *map(str, Path(__file__).resolve().parents)]
    for c in cands:
        if c and (Path(c) / "trend.py").exists() and (Path(c) / "fetch.py").exists() and (Path(c) / "market.py").exists():
            return Path(c).resolve()
    sys.exit("找不到 fetch.py / trend.py / market.py。用 --project 指定 a-share-trend 项目目录。")


def import_project(proj: Path):
    global fetch, trend, market
    sys.path.insert(0, str(proj))
    import fetch as _f  # noqa
    import trend as _t  # noqa
    import market as _m  # noqa
    fetch, trend, market = _f, _t, _m


def log(msg: str):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 取数
def board_names(tag: str) -> list[str]:
    try:
        return fetch._ak().stock_board_industry_name_em()["板块名称"].astype(str).tolist()
    except Exception as e:  # noqa
        suffix = f"_{tag}_{DAYS}.csv"
        cached = sorted(p.name[len("sector_"):-len(suffix)] for p in fetch.CACHE_DIR.glob(f"sector_*{suffix}"))
        if cached:
            log(f"[板块列表] 接口失败（{e!r:.80}），改用缓存中的 {len(cached)} 个板块")
            return cached
        raise EMUnavailable(f"板块列表获取失败，且没有 {tag} 的缓存：{e!r}") from e


def fetch_boards(names: list[str], end, tag: str, abort_after: int | None = None):
    """逐个取东财板块。abort_after：连续这么多个未缓存板块失败就抛 EMUnavailable（不再继续打东财）。"""
    data, failed = {}, {}
    streak = 0

    def one(n) -> bool:
        info = {"kind": "sector", "code": n, "symbol": n, "name": n}
        cached = (fetch.CACHE_DIR / f"sector_{n}_{tag}_{DAYS}.csv").exists()
        ok = True
        try:
            data[n] = fetch.get_history(info, DAYS, end_date=end)
            failed.pop(n, None)
        except Exception as e:  # noqa
            failed[n] = str(e).splitlines()[-1][:80] if str(e) else repr(e)[:80]
            ok = cached  # 只统计真正打了接口的失败
        if not cached:
            time.sleep(0.35)  # 东财限频
        return ok

    t0 = time.time()
    for i, n in enumerate(names, 1):
        streak = 0 if one(n) else streak + 1
        if abort_after and streak >= abort_after:
            raise EMUnavailable(f"连续 {streak} 个板块取数失败，最近一个：{n}：{failed.get(n)}")
        if i % 50 == 0:
            log(f"[{i}/{len(names)}] 已用 {time.time() - t0:.0f}s，失败 {len(failed)}")
    if failed:  # 失败的再试一轮
        log(f"重试 {len(failed)} 个失败板块…")
        for n in list(failed):
            time.sleep(1.0)
            one(n)
    return data, failed


# ---------------------------------------------------------------- 备用源：同花顺行业 + 腾讯指数
def _jsonp(text: str):
    return json.loads(text[text.find("(") + 1: text.rfind(")")])


def _ths_get(url: str, hdr: dict, tries: int = 3):
    """d.10jqka 并发稍高就会断连（ConnectionReset），每个请求自带退避重试。"""
    import requests
    for i in range(tries):
        try:
            r = requests.get(url, headers=hdr, timeout=20)
            r.raise_for_status()
            return _jsonp(r.text)
        except Exception:  # noqa
            if i == tries - 1:
                raise
            time.sleep(2 + 3 * i)


def ths_headers() -> dict:
    """d.10jqka.com.cn 需要 hexin-v cookie，用 akshare 自带的 ths.js 生成。"""
    import py_mini_racer
    from akshare.stock.board import stock_board_industry_ths as m
    js = py_mini_racer.MiniRacer()
    js.eval(m._get_file_content_ths("ths.js"))
    return {"User-Agent": UA, "Referer": "http://q.10jqka.com.cn", "Host": "d.10jqka.com.cn",
            "Cookie": f"v={js.call('v')}"}


def ths_codes() -> dict[str, str]:
    """行业名 -> 同花顺代码。优先读随 skill 附带的 json（q.10jqka 页面常被封），没有时再抓一次并保存。"""
    if THS_CODES_FILE.exists():
        return json.loads(THS_CODES_FILE.read_text(encoding="utf-8"))
    from akshare.stock.board import stock_board_industry_ths as m
    codes = m._get_stock_board_industry_name_ths()
    THS_CODES_FILE.write_text(json.dumps(codes, ensure_ascii=False, indent=0), encoding="utf-8")
    return codes


def ths_board(code: str, hdr: dict, end: dt.date | None) -> pd.DataFrame:
    end_d = end or dt.date.today()
    start = pd.Timestamp(end_d - dt.timedelta(days=THS_DAYS))
    rows = []
    for year in range(start.year, end_d.year + 1):
        js = _ths_get(f"https://d.10jqka.com.cn/v4/line/bk_{code}/01/{year}.js", hdr)
        rows += [x.split(",")[:7] for x in js.get("data", "").split(";") if x]
    df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume", "amount"])
    df["date"] = pd.to_datetime(df["date"], format="%Y%m%d")
    for c in df.columns[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df[(df["date"] >= start) & (df["date"] <= pd.Timestamp(end_d))]
    if end is None:  # 年度文件晚上才更新当日，当日K线单独取（盘中为未收盘的K线）
        df = df[df["date"] < pd.Timestamp(end_d)]
        t = _ths_get(f"https://d.10jqka.com.cn/v4/line/bk_{code}/01/today.js", hdr)[f"bk_{code}"]
        if str(t.get("1")) == end_d.strftime("%Y%m%d") and t.get("11"):
            bar = {"date": pd.Timestamp(end_d), "open": float(t["7"]), "high": float(t["8"]), "low": float(t["9"]),
                   "close": float(t["11"]), "volume": float(t["13"]), "amount": float(t["19"] or "nan")}
            df = pd.concat([df, pd.DataFrame([bar])], ignore_index=True)
    return df.reset_index(drop=True)


def ths_fetch_boards(end, tag: str, cache_ok: bool):
    """同花顺 90 个行业：首轮 3 线程，之后单线程补取；收盘后的结果按日缓存（thsboard_<名>_<日期>_800.csv）。"""
    from concurrent.futures import ThreadPoolExecutor
    codes = ths_codes()
    hdr = ths_headers()
    data, failed = {}, {}

    def one(item):
        n, code = item
        p = fetch.CACHE_DIR / f"thsboard_{n}_{tag}_{DAYS}.csv"
        if p.exists():
            return n, fetch._norm(pd.read_csv(p)), None
        try:
            df = ths_board(code, hdr, end)
            if len(df) < 260:
                return n, None, f"仅 {len(df)} 行"
            if cache_ok:
                fetch.CACHE_DIR.mkdir(parents=True, exist_ok=True)
                df.to_csv(p, index=False)
            return n, df, None
        except Exception as e:  # noqa
            return n, None, repr(e)[:80]

    t0 = time.time()
    for attempt in range(3):
        todo = [(n, c) for n, c in codes.items() if n not in data]
        if not todo:
            break
        if attempt:
            log(f"第 {attempt + 1} 轮：单线程重试 {len(todo)} 个失败的同花顺行业…")
            time.sleep(10)
            hdr = ths_headers()
        with ThreadPoolExecutor(1 if attempt else 3) as ex:
            for n, df, err in ex.map(one, todo):
                if df is not None:
                    data[n] = df
                    failed.pop(n, None)
                else:
                    failed[n] = err
    log(f"同花顺行业 {len(data)}/{len(codes)}，用时 {time.time() - t0:.0f}s")
    return list(codes), data, failed


def breadth_fallback() -> dict:
    """不走东财的涨跌家数：先用乐咕乐股市场活跃度（含真实涨跌停），再退到同花顺行业一览加总。"""
    try:
        for i in range(3):  # 这条线路偶尔断连，重试两次
            try:
                d = fetch._ak().stock_market_activity_legu()
                break
            except Exception:  # noqa
                if i == 2:
                    raise
                time.sleep(3 + 3 * i)
        kv = dict(zip(d["item"].astype(str), d["value"]))
        when = str(kv.get("统计日期", ""))
        if not when.startswith(str(dt.date.today())):
            raise ValueError(f"统计日期 {when} 不是今天")
        num = lambda k: int(float(kv[k]))  # noqa: E731
        return {"来源": f"乐咕乐股市场活跃度（{when}）", "上涨": num("上涨"), "下跌": num("下跌"), "平盘": num("平盘"),
                "涨停": num("涨停"), "跌停": num("跌停"), "真实涨停": num("真实涨停"), "真实跌停": num("真实跌停"),
                "活跃度": kv.get("活跃度")}
    except Exception as e:  # noqa
        legu_err = repr(e)[:80]
    out = ths_breadth()
    out["乐咕失败"] = legu_err
    return out


def ths_breadth() -> dict:
    """同花顺行业一览按行业加总的涨跌家数（q.10jqka 页面，可能被封）。"""
    try:
        s = fetch._ak().stock_board_industry_summary_ths()
    except Exception as e:  # noqa
        return {"错误": f"同花顺涨跌家数获取失败：{e!r}"[:150]}
    up, down = int(s["上涨家数"].sum()), int(s["下跌家数"].sum())
    return {"来源": "同花顺行业一览（按行业加总，无涨跌停统计）", "上涨": up, "下跌": down,
            "上涨占比%": round(up / max(up + down, 1) * 100, 1),
            "行业涨跌中位数%": round(float(pd.to_numeric(s["涨跌幅"], errors="coerce").median()), 2),
            "成交额(亿)": round(float(pd.to_numeric(s["总成交额"], errors="coerce").sum()))}


def tencent_bars(symbols: list[str]) -> dict[str, dict]:
    """腾讯实时行情（qt.gtimg.cn），字段：3 现价 4 昨收 5 今开 30 时间 33 最高 34 最低 36 成交量(手) 37 成交额(万)。"""
    import requests
    r = requests.get("http://qt.gtimg.cn/q=" + ",".join(symbols), timeout=15)
    r.encoding = "gbk"
    out = {}
    for line in r.text.split(";"):
        if "=" not in line:
            continue
        key, val = line.strip().split("=", 1)
        f = val.strip('"').split("~")
        if len(f) < 38 or not f[30][:8].isdigit():
            continue
        out[key.replace("v_", "")] = {
            "date": pd.Timestamp(dt.datetime.strptime(f[30][:8], "%Y%m%d").date()),
            "open": float(f[5]), "high": float(f[33]), "low": float(f[34]), "close": float(f[3]),
            "prev": float(f[4]), "vol_lots": float(f[36]), "amount": float(f[37]) * 1e4}
    return out


def add_today_bar(df: pd.DataFrame, bar: dict) -> tuple[pd.DataFrame, bool]:
    """用实时行情补齐/刷新当日K线：最后一根早于当日且前收吻合则追加；最后一根就是当日则覆盖。"""
    last = df["date"].iloc[-1]
    if bar["date"] < last or (bar["date"] == last and abs(df["close"].iloc[-1] - bar["close"]) < 1e-6):
        return df, False
    prev = df["close"].iloc[-1] if bar["date"] > last else df["close"].iloc[-2]
    if not prev or abs(bar["prev"] / prev - 1) > 0.002:
        log(f"[指数] 实时行情前收 {bar['prev']} 与缓存 {prev} 不一致，不补当日K线")
        return df, False
    ref = df["volume"].tail(20).median()  # 成交量单位跟随缓存（股或手）
    vol = min((bar["vol_lots"] * 100, bar["vol_lots"]), key=lambda v: abs(np.log(max(v, 1) / max(ref, 1))))
    row = {"date": bar["date"], "open": bar["open"], "high": bar["high"], "low": bar["low"],
           "close": bar["close"], "volume": vol}
    if "amount" in df.columns:
        row["amount"] = bar["amount"]
    base = df[df["date"] < bar["date"]]
    return pd.concat([base, pd.DataFrame([row])], ignore_index=True), True


# ---------------------------------------------------------------- 指标
def metrics(df: pd.DataFrame, bench: pd.DataFrame | None) -> dict:
    r = trend.analyze(df, bench)
    d = trend.add_indicators(df)
    c, last = d["close"], d.iloc[-1]

    def pct(k):
        return round((c.iloc[-1] / c.iloc[-1 - k] - 1) * 100, 2) if len(c) > k else None

    def dist(x):
        return round((last["close"] / x - 1) * 100, 1) if pd.notna(x) and x else None

    w = d.set_index("date")["close"].resample("W-FRI").last().dropna()
    ma30 = w.rolling(30).mean().iloc[-1] if len(w) >= 30 else np.nan
    tail250 = d.tail(250)
    hi250, lo60, hi60 = tail250["high"].max(), d["low"].tail(60).min(), d["high"].tail(60).max()
    hz, rs = r["周期趋势"], r.get("相对强弱", {})
    return {
        "趋势分": market._score(r), "综合判断": r["综合判断"],
        "短期": hz["短期"]["趋势"], "中期": hz["中期"]["趋势"], "长期": hz["长期"]["趋势"],
        "短期分": hz["短期"].get("得分"), "中期分": hz["中期"].get("得分"), "长期分": hz["长期"].get("得分"),
        "阶段": r["Weinstein阶段"].get("阶段"), "ADX": r["趋势强度"]["ADX"],
        "结构": r["波段结构"].get("结构"), "MACD": r["MACD"]["状态"], "RSI": r["RSI14"],
        "收盘": round(float(last["close"]), 3), "前收": round(float(c.iloc[-2]), 3),
        "当日%": pct(1), "5日%": pct(5), "20日%": pct(20), "60日%": pct(60), "250日%": pct(250),
        "距MA20%": dist(last["MA20"]), "距MA60%": dist(last["MA60"]), "距MA250%": dist(last["MA250"]),
        "距30周线%": dist(ma30),
        "MA20": round(float(last["MA20"]), 2), "MA60": round(float(last["MA60"]), 2),
        "MA250": round(float(last["MA250"]), 2) if pd.notna(last["MA250"]) else None,
        "60日高": round(float(hi60), 2), "60日低": round(float(lo60), 2),
        "距250日高%": dist(hi250), "距60日低%": dist(lo60),
        "年高距今日": int(len(d) - 1 - tail250["high"].idxmax()),
        "20日超额%": rs.get("20日超额%"), "60日超额%": rs.get("60日超额%"), "120日超额%": rs.get("120日超额%"),
        "RS线": rs.get("相对强弱线", ""), "量能": r["量能"].get("量能", ""), "最新": r["最新日期"],
    }


def assign_tiers(df: pd.DataFrame) -> pd.Series:
    med60 = df["60日%"].median()

    def tier(x):
        if str(x["综合判断"]).startswith(("上升趋势", "偏多")) or x["趋势分"] >= 1:
            return "A"
        if x["趋势分"] > -1:
            return "B"
        if x["250日%"] is not None and pd.notna(x["250日%"]) and x["250日%"] >= 0 and (x["距250日高%"] or 0) <= -20:
            return "C"
        return "D" if (x["60日%"] if pd.notna(x["60日%"]) else -999) >= med60 else "E"

    return df.apply(tier, axis=1)


def breadth_live() -> dict:
    """全市场涨跌家数；涨跌停按各板块涨跌幅限制估算（主板10%、ST 5%、创业/科创20%、北交所30%）。"""
    try:
        df = fetch._ak().stock_zh_a_spot_em()
    except Exception as e:  # noqa
        return {"错误": f"涨跌家数获取失败：{e!r}"[:150]}
    code, name = df["代码"].astype(str).str.zfill(6), df["名称"].astype(str)
    chg = pd.to_numeric(df["涨跌幅"], errors="coerce")
    ok = chg.notna() & ~name.str.match(r"^[NC]")  # 排除新股首日等无涨跌幅限制的
    lim = pd.Series(10.0, index=df.index)
    lim[code.str.startswith(("300", "301", "688", "689"))] = 20
    lim[code.str.startswith(("4", "8", "92"))] = 30
    lim[name.str.contains("ST") & (lim == 10)] = 5
    return {"上涨": int((chg > 0).sum()), "下跌": int((chg < 0).sum()), "平盘": int((chg == 0).sum()),
            "涨停(估)": int((ok & (chg >= lim * 0.985)).sum()), "跌停(估)": int((ok & (chg <= -lim * 0.985)).sum()),
            "中位数涨跌%": round(float(chg.median()), 2),
            "成交额(亿)": round(float(pd.to_numeric(df["成交额"], errors="coerce").sum()) / 1e8)}


def holdings_codes(arg: str, proj: Path) -> list[str]:
    if arg.lower() == "none":
        return []
    if arg.lower() == "auto":
        pdir = proj / "positions"
        if not pdir.exists():
            return []
        return [m.group(1) for p in sorted(pdir.iterdir()) if p.is_dir() and (m := re.match(r"(\d{6})_", p.name))]
    return [c.strip() for c in arg.split(",") if c.strip()]


def holdings_rows(codes: list[str], full: pd.DataFrame) -> list[dict]:
    out = []
    for c in codes:
        try:
            info = fetch._ak().stock_individual_info_em(symbol=c)
            kv = dict(zip(info["item"], info["value"]))
            ind, nm = str(kv.get("行业", "")), str(kv.get("股票简称", ""))
        except Exception as e:  # noqa
            out.append({"代码": c, "错误": f"行业查询失败：{e!r}"[:100]})
            continue
        row = full[full["板块"] == ind]
        rec = {"代码": c, "名称": nm, "所属行业": ind}
        if len(row):
            x = row.iloc[0]
            rec.update({k: x[k] for k in ("档", "趋势分", "短期", "中期", "长期", "阶段", "当日%", "60日%",
                                           "250日%", "距250日高%", "距MA20%", "距MA60%", "MA60", "RS线")})
            rec["档"] = f"{x['档']} {TIERS[x['档']]}"
        else:
            rec["说明"] = "该行业不在本次扫描结果中，可在全量 CSV 里按名称查找更细的行业"
        out.append(rec)
    return out


# ---------------------------------------------------------------- 输出
def short(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    if "RS线" in df:
        df["RS线"] = df["RS线"].astype(str).str.replace(r"（.*）", "", regex=True)
    if "MACD" in df:
        df["MACD"] = df["MACD"].astype(str).str.replace(r"（.*）", "", regex=True)
    if "综合判断" in df:
        df["综合判断"] = df["综合判断"].astype(str).str.split("，").str[0].str.replace(r"（.*）", "", regex=True)
    return df


def show(title: str, df: pd.DataFrame, cols: list[str]):
    print(f"\n### {title}")
    if df.empty:
        print("（无）")
        return
    print(short(df)[[c for c in cols if c in df.columns]].to_string(index=False))


def main():
    p = argparse.ArgumentParser(description="A 股全市场行业位置扫描")
    p.add_argument("--date", help="历史回看截止日期，如 2026-11-27")
    p.add_argument("--project", help="a-share-trend 项目目录（含 fetch.py/trend.py/market.py）")
    p.add_argument("--holdings", default="auto", help="持仓代码，逗号分隔；auto=读 positions/ 目录；none=不看")
    p.add_argument("--out", help="数据保存目录，默认 <项目>/market/行业位置/data")
    p.add_argument("--no-save", action="store_true")
    p.add_argument("--no-breadth", action="store_true", help="跳过全市场涨跌家数快照（约省 1.5 分钟）")
    p.add_argument("--top", type=int, default=12, help="各细分列表显示条数")
    p.add_argument("--source", choices=["auto", "em", "ths"], default="auto",
                   help="板块数据源：auto=东财，限流时自动改用同花顺；em=只用东财；ths=只用同花顺")
    a = p.parse_args()

    proj = find_project(a.project)
    import_project(proj)
    end = fetch.parse_date(a.date)
    tag = (end or dt.date.today()).strftime("%Y%m%d")
    pd.set_option("display.width", 260, "display.max_rows", 600, "display.max_columns", 40,
                  "display.unicode.east_asian_width", True)

    # 指数（新浪日线收盘后一段时间内不含当日K线：用腾讯实时行情补上并回写缓存）
    live_bars, patched = {}, []
    if end is None:
        try:
            live_bars = tencent_bars(fetch.MAIN_INDICES)
        except Exception as e:  # noqa
            log(f"[指数] 腾讯实时行情获取失败，不补当日K线：{e!r:.80}")

    def get_index(sym: str) -> pd.DataFrame:
        df = fetch.get_history(fetch.resolve(sym, "index"), DAYS, end_date=end)
        if sym in live_bars:
            df, changed = add_today_bar(df, live_bars[sym])
            if changed:
                patched.append(sym)
                try:
                    df.assign(date=df["date"].dt.strftime("%Y-%m-%d")).to_csv(
                        fetch.CACHE_DIR / f"index_{sym}_{tag}_{DAYS}.csv", index=False)
                except OSError:
                    pass
        return df

    idx_rows, idx_df = [], {}
    for sym in fetch.MAIN_INDICES:
        try:
            idx_df[sym] = get_index(sym)
        except Exception as e:  # noqa
            idx_rows.append({"指数": fetch.INDEX_NAMES.get(sym, sym), "代码": sym, "错误": str(e)[:100]})
    bench = idx_df["sh000300"] if "sh000300" in idx_df else get_index("sh000300")
    for sym, df in idx_df.items():
        try:
            idx_rows.append({"指数": fetch.INDEX_NAMES.get(sym, sym), "代码": sym,
                             **metrics(df, None if sym == "sh000300" else bench)})
        except Exception as e:  # noqa
            idx_rows.append({"指数": fetch.INDEX_NAMES.get(sym, sym), "代码": sym, "错误": f"分析失败：{e}"[:100]})
    if patched:
        log(f"[指数] 已用腾讯实时行情补齐当日K线：{patched}")
    idx = pd.DataFrame(idx_rows)
    hs_day = float(idx.loc[idx["代码"] == "sh000300", "当日%"].iloc[0]) if "当日%" in idx else 0.0

    def rel(x, y, n=60):
        if x not in idx_df or y not in idx_df:
            return None
        m = idx_df[x][["date", "close"]].merge(idx_df[y][["date", "close"]], on="date")
        if len(m) <= n:
            return None
        return round(((m.close_x.iloc[-1] / m.close_x.iloc[-1 - n]) - (m.close_y.iloc[-1] / m.close_y.iloc[-1 - n])) * 100, 2)

    style = {"大盘-小盘(上证50-中证1000,60日%)": rel("sh000016", "sh000852"),
             "成长-价值(创业板指-上证50,60日%)": rel("sz399006", "sh000016"),
             "科创-沪深300(60日%)": rel("sh000688", "sh000300")}

    # 板块：东财优先；auto 模式下东财不可用就整体改用同花顺 90 个行业（两套口径不混用）
    use_ths, em_error = a.source == "ths", None
    if not use_ths:
        try:
            names = board_names(tag)
            log(f"扫描 {len(names)} 个行业板块（已缓存的直接读取）…")
            data, failed = fetch_boards(names, end, tag, EM_ABORT_AFTER if a.source == "auto" else None)
        except EMUnavailable as e:
            if a.source == "em":
                sys.exit(str(e))
            em_error, use_ths = str(e), True
            log(f"[东财不可用] {e}\n改用同花顺 90 个行业（d.10jqka.com.cn）…")
    if use_ths:
        now0 = dt.datetime.now()
        cache_ok = end is not None or now0.weekday() >= 5 or now0.time() >= dt.time(15, 5)  # 盘中结果不缓存
        names, data, failed = ths_fetch_boards(end, tag, cache_ok)
        if not data:
            sys.exit(f"东财和同花顺都没有取到板块数据。同花顺失败示例：{list(failed.items())[:3]}")
    group = names if use_ths else L1  # 同花顺行业没有申万一级，整体作为一组分档
    src_label = "同花顺行业（东财不可用时的备用源，非申万口径）" if use_ths else "东财行业板块"
    rows = []
    for n, df in data.items():
        try:
            rows.append({"板块": n, "一级": n in group, **metrics(df, bench)})
        except Exception as e:  # noqa
            failed[n] = f"分析失败：{e}"[:80]
    full = pd.DataFrame(rows)
    full["档"] = assign_tiers(full)
    l1 = full[full["一级"]].copy()
    l1["档"] = assign_tiers(l1)  # 一级行业用一级内部的中位数分档
    full.loc[l1.index, "档"] = l1["档"]
    full = full.sort_values(["趋势分", "60日超额%"], ascending=False).reset_index(drop=True)
    l1 = l1.sort_values(["档", "趋势分", "60日%"], ascending=[True, False, False])
    # 细分去重：Ⅱ/Ⅲ 级与上级同一条 K 线，保留最短名字
    sub = (full.assign(_len=full["板块"].str.len()).sort_values("_len")
           .drop_duplicates(["收盘", "60日%", "250日%"]).drop(columns="_len"))
    sub = sub.sort_values(["趋势分", "60日超额%"], ascending=False)

    latest = full["最新"].mode().iloc[0]
    stale = full[full["最新"] != latest]["板块"].tolist()
    med_day = float(full["当日%"].median())
    cyb_day = float(idx.loc[idx["代码"] == "sz399006", "当日%"].iloc[0]) if "当日%" in idx else 0.0
    abnormal = abs(hs_day) >= 2 or abs(cyb_day) >= 4 or abs(med_day) >= 3
    now = dt.datetime.now()
    intraday = end is None and latest == str(now.date()) and now.weekday() < 5 and dt.time(9, 15) <= now.time() < dt.time(15, 5)

    n = len(full)
    up = int(full["综合判断"].str.startswith(("上升趋势", "偏多")).sum())
    breadth = {
        "板块数": n, "上升/偏多": up, "上升/偏多占比%": round(up / n * 100, 1),
        "下降/偏空": int(full["综合判断"].str.startswith(("下降趋势", "偏空")).sum()),
        "站上MA20": int((full["距MA20%"] > 0).sum()), "站上MA60": int((full["距MA60%"] > 0).sum()),
        "站上MA250": int((full["距MA250%"] > 0).sum()),
        "站上MA20占比%": round((full["距MA20%"] > 0).mean() * 100, 1),
        "站上MA60占比%": round((full["距MA60%"] > 0).mean() * 100, 1),
        "阶段分布": {f"第{int(k)}阶段": int(v) for k, v in full["阶段"].value_counts().sort_index().items() if pd.notna(k)},
        "60日涨跌中位数%": round(float(full["60日%"].median()), 2),
        "距250日高中位数%": round(float(full["距250日高%"].median()), 1),
        "当日涨跌中位数%": round(med_day, 2),
    }
    live = ({"说明": "历史回看，无当日涨跌家数快照"} if end is not None else
            {"说明": "已用 --no-breadth 跳过"} if a.no_breadth else
            breadth_fallback() if use_ths else breadth_live())
    if "错误" in live and not use_ths:  # 东财涨跌家数快照失败时也退到备用源
        live = {**breadth_fallback(), "东财失败": live["错误"][:80]}

    # 信号
    repair = sub[(sub["中期分"] <= -1) & (sub["距MA60%"] > 0) & (sub["短期分"] >= 2)]
    a_sub = sub[sub["档"] == "A"]
    why = pd.DataFrame({"大涨日逆跌": (a_sub["当日%"] < 0) & (hs_day > 1),
                        "零轴上死叉": a_sub["MACD"] == "零轴上死叉（回调）",
                        "RS线向下": a_sub["RS线"].astype(str).str.startswith("向下")})
    loosen = a_sub[why.any(axis=1)].assign(
        松动原因=why[why.any(axis=1)].apply(lambda r: "+".join(k for k, v in r.items() if v), axis=1))
    loosen = loosen.assign(_n=loosen["松动原因"].str.count(r"\+")).sort_values(
        ["_n", "当日%"], ascending=[False, True]).drop(columns="_n")
    contra = sub[(np.sign(sub["当日%"]) != np.sign(hs_day))] if abs(hs_day) >= 1 else sub.iloc[0:0]
    contra = contra.sort_values("当日%", ascending=hs_day > 0)  # 大涨日先列跌得最多的，大跌日先列涨得最多的

    codes = holdings_codes(a.holdings, proj)
    if use_ths:  # 个股行业查询走东财接口，限流时不再调用
        hold = [{"代码": c, "说明": "东财不可用，未查询所属行业；可在全量 CSV 里按同花顺行业名查找"} for c in codes]
    else:
        hold = holdings_rows(codes, full) if codes else []

    # ---------------- 打印
    print(f"# 行业位置扫描  数据截至 {latest} 收盘{'（盘中，最新K线未收盘）' if intraday else ''}")
    print(f"数据源：{src_label}" + (f"\n东财不可用原因：{em_error[:160]}" if em_error else ""))
    if patched:
        print(f"指数当日K线由腾讯实时行情补齐：{', '.join(patched)}")
    if end is not None and str(end) != latest:
        print(f"（{end} 非交易日，按之前最近交易日 {latest} 计算）")
    print(f"板块：成功 {n} / 共 {len(names)}，失败 {len(failed)}" + (f"：{list(failed)[:10]}" if failed else ""))
    if stale:
        print(f"最新日期不是 {latest} 的板块（停更或新设）：{stale[:10]}")
    print(f"\n## 当日\n沪深300 {hs_day:+.2f}%，创业板指 {cyb_day:+.2f}%，板块涨跌中位数 {med_day:+.2f}%"
          + ("  →【异动日】单日波动很大，趋势分滞后；需查新闻说明驱动" if abnormal else ""))
    print("全市场：", json.dumps(live, ensure_ascii=False))

    show("主要指数", idx, ["指数", "阶段", "综合判断", "短期", "中期", "当日%", "60日%", "距MA20%", "距MA60%",
                          "距MA250%", "距30周线%", "MA60", "前收", "60日低", "ADX"])
    print("\n风格（正值=前者强）：", json.dumps(style, ensure_ascii=False))
    print("\n## 宽度\n", json.dumps(breadth, ensure_ascii=False))
    grp = "同花顺行业" if use_ths else "申万一级"
    print(f"\n## {grp}分档（组内 60日涨跌中位数 {l1['60日%'].median():.2f}%）")
    for t, nm in TIERS.items():
        print(f"  {t} = {nm}：{'、'.join(l1.loc[l1['档'] == t, '板块']) or '（无）'}")
    cols = ["档", "板块", "趋势分", "阶段", "短期", "中期", "长期", "当日%", "60日%", "250日%", "距250日高%",
            "距MA60%", "60日超额%", "RS线", "MACD"]
    show(f"{grp}明细", l1, cols)
    cols_s = ["档", "板块", "趋势分", "阶段", "短期", "中期", "长期", "当日%", "60日%", "250日%", "距250日高%",
              "距MA60%", "60日超额%", "RS线"]
    k = a.top
    print("\n## " + ("板块列表（同花顺行业，与上表同一组）" if use_ths else "细分板块（已去掉Ⅱ/Ⅲ重复）"))
    show(f"A档上升趋势（按60日超额，共{len(a_sub)}）", a_sub.sort_values("60日超额%", ascending=False).head(k), cols_s)
    show(f"A档领涨松动（共{len(loosen)}，触发条件多的在前）", loosen.head(k), ["松动原因"] + cols_s)
    show(f"修复领先（中期仍弱但已站上MA60、短期强势，共{len(repair)}）", repair.head(k), cols_s)
    show(f"当日涨幅前{k}", sub.sort_values("当日%", ascending=False).head(k), cols_s)
    show(f"当日涨幅后{k}", sub.sort_values("当日%").head(k), cols_s)
    if len(contra):
        show(f"与沪深300当日方向相反（共{len(contra)}）", contra.head(k), cols_s)
    show(f"C档高位回撤（按距年高，共{int((sub['档'] == 'C').sum())}）",
         sub[sub["档"] == "C"].sort_values("距250日高%").head(k), cols_s)
    show(f"距250日高点最深{k}", sub.sort_values("距250日高%").head(k), cols_s)
    if hold:
        print("\n## 持仓所在行业")
        for h in hold:
            print(" ", json.dumps(h, ensure_ascii=False, default=str))

    if not a.no_save:
        out = Path(a.out) if a.out else proj / "market" / "行业位置" / "data"
        out.mkdir(parents=True, exist_ok=True)
        sfx = "_同花顺" if use_ths else ""  # 两套口径分开存，避免和东财结果互相覆盖
        f_csv, f_json = out / f"{latest}_板块全量{sfx}.csv", out / f"{latest}_汇总{sfx}.json"
        full.to_csv(f_csv, index=False, encoding="utf-8-sig")
        summary = {"数据截至": latest, "数据源": src_label, "东财不可用原因": em_error, "指数补当日K线": patched,
                   "盘中": intraday, "异动日": abnormal, "失败板块": failed,
                   "当日": {"沪深300%": hs_day, "创业板指%": cyb_day, "板块中位数%": med_day}, "全市场": live,
                   "指数": idx.to_dict("records"), "风格": style, "宽度": breadth,
                   "一级分档": l1[cols].to_dict("records"),
                   "领涨松动": dict(zip(loosen["板块"], loosen["松动原因"])), "修复领先": repair["板块"].tolist(),
                   "持仓": hold}
        f_json.write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        print(f"\n已保存：{f_csv}\n        {f_json}")


if __name__ == "__main__":
    main()
