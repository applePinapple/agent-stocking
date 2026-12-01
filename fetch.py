"""A 股行情数据获取：个股 / ETF / 指数 / 行业板块 / 概念板块。

每类标的都有多个数据源按顺序回退，并同时兼容 akshare 1.20.4x 改名前后的函数名。
所有数据统一成列：date, open, high, low, close, volume, amount（按日期升序）。

用法：
    python fetch.py 600519                 # 自动识别类型，打印最近几行
    python fetch.py 沪深300 --out hs300.csv
    python fetch.py 半导体 --type sector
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

import pandas as pd

CACHE_DIR = Path(os.environ.get("A_SHARE_TREND_CACHE", Path.home() / ".cache" / "a-share-trend"))

# 常用指数别名 -> 带市场前缀代码
INDEX_ALIASES = {
    "上证指数": "sh000001", "上证综指": "sh000001", "大盘": "sh000001", "沪指": "sh000001",
    "深证成指": "sz399001", "深成指": "sz399001",
    "创业板指": "sz399006", "创业板": "sz399006",
    "科创50": "sh000688", "上证50": "sh000016",
    "沪深300": "sh000300", "中证500": "sh000905", "中证1000": "sh000852",
    "中证800": "sh000906", "中证全指": "sh000985", "深证100": "sz399330",
    "创业板50": "sz399673", "北证50": "bj899050", "国证2000": "sz399303",
    "红利指数": "sh000015", "中证红利": "sh000922",
}
MAIN_INDICES = ["sh000001", "sz399001", "sz399006", "sh000688", "sh000016",
                "sh000300", "sh000905", "sh000852"]
INDEX_NAMES = {v: k for k, v in reversed(list(INDEX_ALIASES.items()))}
INDEX_NAMES.update({"sh000001": "上证指数", "sz399006": "创业板指"})

ETF_PREFIXES = ("51", "52", "56", "58", "15", "16", "18")
COLMAP = {"日期": "date", "开盘": "open", "开盘价": "open", "收盘": "close", "收盘价": "close",
          "最高": "high", "最高价": "high", "最低": "low", "最低价": "low",
          "成交量": "volume", "成交额": "amount"}


def _ak():
    try:
        import akshare as ak  # noqa
        return ak
    except ImportError:
        sys.exit("缺少 akshare：pip install akshare --upgrade")


# ---------------------------------------------------------------- 代码识别
def market_prefix(code: str, kind: str) -> str:
    if kind == "index":
        if code.startswith("399"):
            return "sz"
        if code.startswith("899"):
            return "bj"
        return "sh"
    if kind == "etf":
        return "sh" if code.startswith("5") else "sz"
    if code.startswith(("60", "68", "90")):
        return "sh"
    if code.startswith(("8", "4", "92")):
        return "bj"
    return "sz"


def resolve(query: str, kind: str | None = None) -> dict:
    """把用户输入（代码/名称）解析成 {kind, code, symbol, name}。
    kind ∈ stock / etf / index / sector(行业) / concept(概念)。"""
    q = query.strip()
    if kind in ("sector", "concept"):
        return {"kind": kind, "code": q, "symbol": q, "name": q}
    if q in INDEX_ALIASES:
        sym = INDEX_ALIASES[q]
        return {"kind": "index", "code": sym[2:], "symbol": sym, "name": q}
    m = re.fullmatch(r"(sh|sz|bj|SH|SZ|BJ)?\.?(\d{6})(\.(SH|SZ|BJ|sh|sz|bj))?", q)
    if m:
        pre = (m.group(1) or m.group(4) or "").lower()
        code = m.group(2)
        if kind is None:
            if pre and ((pre == "sh" and code.startswith("000")) or (pre == "sz" and code.startswith("399"))
                        or (pre == "bj" and code.startswith("899"))) or code.startswith(("399", "899")):
                kind = "index"
            elif code.startswith(ETF_PREFIXES):
                kind = "etf"
            else:
                kind = "stock"
        pre = pre or market_prefix(code, kind)
        sym = pre + code
        name = INDEX_NAMES.get(sym, "") if kind == "index" else ""
        return {"kind": kind, "code": code, "symbol": sym, "name": name}
    # 中文名称：依次在个股、ETF、行业、概念里查找
    ak = _ak()
    lookups = []
    if kind in (None, "stock"):
        lookups.append(("stock", lambda: ak.stock_info_a_code_name(), "code", "name"))
    if kind in (None, "etf"):
        lookups.append(("etf", lambda: ak.fund_etf_spot_em(), "代码", "名称"))
    for k, fn, ccol, ncol in lookups:
        try:
            df = fn()
            hit = df[df[ncol].astype(str) == q]
            if hit.empty:
                hit = df[df[ncol].astype(str).str.contains(re.escape(q))]
            if not hit.empty:
                code = str(hit.iloc[0][ccol]).zfill(6)
                return {"kind": k, "code": code, "symbol": market_prefix(code, k) + code,
                        "name": str(hit.iloc[0][ncol])}
        except Exception as e:  # noqa
            print(f"[resolve] {k} 名称查询失败: {e!r}"[:200], file=sys.stderr)
    for k, fn in (("sector", "stock_board_industry_name_em"), ("concept", "stock_board_concept_name_em")):
        if kind not in (None, k):
            continue
        try:
            names = getattr(ak, fn)()["板块名称"].astype(str).tolist()
            if q in names:
                return {"kind": k, "code": q, "symbol": q, "name": q}
        except Exception as e:  # noqa
            print(f"[resolve] {fn} 失败: {e!r}"[:200], file=sys.stderr)
    raise ValueError(f"无法识别标的：{q}。请提供 6 位代码，或用 --type 指定 stock/etf/index/sector/concept")


# ---------------------------------------------------------------- 数据获取
def _norm(df: pd.DataFrame) -> pd.DataFrame:
    df = df.rename(columns=COLMAP)
    keep = [c for c in ["date", "open", "high", "low", "close", "volume", "amount"] if c in df.columns]
    df = df[keep].copy()
    df["date"] = pd.to_datetime(df["date"])
    for c in keep[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    if "amount" not in df.columns:
        df["amount"] = float("nan")
    return df.dropna(subset=["close"]).sort_values("date").drop_duplicates("date").reset_index(drop=True)


def _fn(ak, *names):
    """返回第一个能用的函数（兼容 akshare 改名前后）。"""
    for n in names:
        f = getattr(ak, n, None)
        if f is not None:
            return f
    raise AttributeError("/".join(names))


def _sources(ak, info: dict, start: str, end: str):
    k, code, sym = info["kind"], info["code"], info["symbol"]
    if k == "stock":
        return [
            ("东财", lambda: _fn(ak, "stock_zh_a_hist_em", "stock_zh_a_hist")(
                symbol=code, period="daily", start_date=start, end_date=end, adjust="qfq")),
            ("新浪", lambda: _fn(ak, "stock_zh_a_hist_sina", "stock_zh_a_daily")(
                symbol=sym, start_date=start, end_date=end, adjust="qfq")),
            ("腾讯", lambda: _fn(ak, "stock_zh_a_hist_tx")(symbol=sym, start_date=start, end_date=end, adjust="qfq")),
        ]
    if k == "etf":
        return [
            ("东财", lambda: _fn(ak, "fund_etf_hist_em")(
                symbol=code, period="daily", start_date=start, end_date=end, adjust="qfq")),
            ("新浪", lambda: _fn(ak, "fund_etf_hist_sina")(symbol=sym)),
        ]
    if k == "index":
        return [
            ("新浪", lambda: _fn(ak, "index_zh_daily_sina", "stock_zh_index_daily")(symbol=sym)),
            ("东财", lambda: _fn(ak, "index_zh_hist_em", "index_zh_a_hist")(
                symbol=code, period="daily", start_date=start, end_date=end)),
            ("东财2", lambda: _fn(ak, "index_zh_daily_em", "stock_zh_index_daily_em")(
                symbol=sym, start_date=start, end_date=end)),
            ("腾讯", lambda: _fn(ak, "index_zh_daily_tx", "stock_zh_index_daily_tx")(symbol=sym)),
        ]
    if k == "sector":
        return [
            ("东财", lambda: _fn(ak, "stock_board_industry_hist_em")(
                symbol=code, start_date=start, end_date=end, period="日k", adjust="")),
            ("同花顺", lambda: _fn(ak, "stock_board_industry_index_ths")(symbol=code, start_date=start, end_date=end)),
        ]
    if k == "concept":
        return [
            ("东财", lambda: _fn(ak, "stock_board_concept_hist_em")(
                symbol=code, period="daily", start_date=start, end_date=end, adjust="")),
            ("同花顺", lambda: _fn(ak, "stock_board_concept_index_ths")(symbol=code, start_date=start, end_date=end)),
        ]
    raise ValueError(k)


def parse_date(s: str | None) -> dt.date | None:
    """接受 2026-01-01 / 2026/1/1 / 2026.01.01 / 20260101。"""
    if not s:
        return None
    s = s.strip().replace("/", "-").replace(".", "-")
    fmt = "%Y-%m-%d" if "-" in s else "%Y%m%d"
    return dt.datetime.strptime(s, fmt).date()


def get_history(info: dict, days: int = 800, use_cache: bool = True,
                end_date: dt.date | None = None) -> pd.DataFrame:
    """按日获取截至 end_date（默认今天）的历史 K 线，向前约 days 个自然日，带缓存。
    指定 end_date 即可做历史回看：分析结果等同于"站在那一天收盘后"看到的趋势。"""
    end_d = end_date or dt.date.today()
    start = (end_d - dt.timedelta(days=days)).strftime("%Y%m%d")
    end = end_d.strftime("%Y%m%d")
    cache = CACHE_DIR / f"{info['kind']}_{info['symbol']}_{end}_{days}.csv"
    if use_cache and cache.exists():
        return _norm(pd.read_csv(cache))
    ak = _ak()
    errors = []
    for label, fn in _sources(ak, info, start, end):
        try:
            df = fn()
            if df is None or len(df) == 0:
                errors.append(f"{label}: 空数据")
                continue
            df = _norm(df)
            df = df[(df["date"] >= pd.Timestamp(start)) & (df["date"] <= pd.Timestamp(end))].reset_index(drop=True)
            if len(df) < 30:
                errors.append(f"{label}: 仅 {len(df)} 行")
                continue
            df.attrs["source"] = label
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                df.to_csv(cache, index=False)
            except OSError:
                pass
            return df
        except Exception as e:  # noqa
            errors.append(f"{label}: {e!r}"[:200])
            time.sleep(0.3)
    raise RuntimeError(f"{info['kind']} {info['symbol']} 所有数据源失败：\n  " + "\n  ".join(errors)
                       + "\n提示：接口名可能又改了，可用 ak.interface_info('<函数名>') 查看替代接口。")


def load_csv(path: str) -> pd.DataFrame:
    return _norm(pd.read_csv(path))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="获取 A 股日 K 线")
    p.add_argument("query")
    p.add_argument("--type", choices=["stock", "etf", "index", "sector", "concept"])
    p.add_argument("--days", type=int, default=800)
    p.add_argument("--date", help="截止日期，如 2026-01-01（默认今天）")
    p.add_argument("--out")
    a = p.parse_args()
    info = resolve(a.query, a.type)
    df = get_history(info, a.days, end_date=parse_date(a.date))
    print(json.dumps(info, ensure_ascii=False), f"来源={df.attrs.get('source')}", f"行数={len(df)}")
    if a.out:
        df.to_csv(a.out, index=False)
        print("已保存", a.out)
    else:
        print(df.tail(5).to_string(index=False))
