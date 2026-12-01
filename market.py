"""大盘总览与板块轮动扫描。

    python market.py overview                 # 主要指数趋势 + 风格对比 + 当日涨跌家数
    python market.py sectors --kind industry   # 行业板块按趋势得分排序
    python market.py sectors --kind concept --top 20
    python market.py overview --date 2026-01-01   # 历史回看（宽度快照只有当日数据，回看时跳过）
    加 --json 输出 JSON
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fetch import INDEX_NAMES, MAIN_INDICES, _ak, get_history, parse_date, resolve  # noqa: E402
from trend import analyze  # noqa: E402


def _score(r: dict) -> float:
    """综合趋势分：中期权重 0.4，长期 0.35，短期 0.25（-4..+4）。"""
    w = {"短期": 0.25, "中期": 0.4, "长期": 0.35}
    tot = sw = 0.0
    for k, x in w.items():
        s = r["周期趋势"][k].get("得分")
        if s is not None:
            tot += s * x
            sw += x
    return round(tot / sw, 2) if sw else 0.0


def breadth_snapshot() -> dict:
    """全市场当日涨跌家数、涨跌停（盘后/盘中快照）。"""
    ak = _ak()
    try:
        df = ak.stock_zh_a_spot_em()
    except Exception as e:  # noqa
        return {"错误": f"涨跌家数获取失败：{e!r}"[:150]}
    chg = pd.to_numeric(df["涨跌幅"], errors="coerce").dropna()
    return {"上涨": int((chg > 0).sum()), "下跌": int((chg < 0).sum()), "平盘": int((chg == 0).sum()),
            "涨幅≥9.8%": int((chg >= 9.8).sum()), "跌幅≤-9.8%": int((chg <= -9.8).sum()),
            "中位数涨跌%": round(float(chg.median()), 2),
            "成交额(亿)": round(float(pd.to_numeric(df["成交额"], errors="coerce").sum()) / 1e8, 0)}


def overview(as_json: bool, end=None):
    bench = get_history(resolve("sh000300", "index"), end_date=end)
    rows, data = [], {}
    for sym in MAIN_INDICES:
        try:
            info = resolve(sym, "index")
            df = get_history(info, end_date=end)
            r = analyze(df, None if sym == "sh000300" else bench)
            data[sym] = df
            rows.append({"指数": INDEX_NAMES.get(sym, sym), "代码": sym, "收盘": r["收盘"],
                         "综合判断": r["综合判断"], "短期": r["周期趋势"]["短期"]["趋势"],
                         "中期": r["周期趋势"]["中期"]["趋势"], "长期": r["周期趋势"]["长期"]["趋势"],
                         "周线阶段": r["Weinstein阶段"].get("描述"), "ADX": r["趋势强度"]["ADX"],
                         "趋势分": _score(r), "60日涨跌%": r["周期趋势"]["中期"].get("60日涨跌%")})
        except Exception as e:  # noqa
            rows.append({"指数": INDEX_NAMES.get(sym, sym), "代码": sym, "错误": str(e)[:120]})
        time.sleep(0.2)

    def rel(a, b, n=60):
        if a not in data or b not in data:
            return None
        m = data[a][["date", "close"]].merge(data[b][["date", "close"]], on="date")
        if len(m) <= n:
            return None
        ra = m["close_x"].iloc[-1] / m["close_x"].iloc[-1 - n] - 1
        rb = m["close_y"].iloc[-1] / m["close_y"].iloc[-1 - n] - 1
        return round((ra - rb) * 100, 2)

    style = {"大盘vs小盘(上证50−中证1000,60日%)": rel("sh000016", "sh000852"),
             "成长vs价值(创业板指−上证50,60日%)": rel("sz399006", "sh000016"),
             "科创vs沪深300(60日%)": rel("sh000688", "sh000300")}
    out = {"指数趋势": rows, "风格对比": style,
           "市场宽度快照": breadth_snapshot() if end is None else {"说明": f"历史回看（截至 {end}），无当日涨跌家数快照"}}
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
        return
    print(pd.DataFrame(rows).to_string(index=False))
    print("\n风格对比（正值=前者更强）：", json.dumps(style, ensure_ascii=False))
    print("市场宽度：", json.dumps(out["市场宽度快照"], ensure_ascii=False))


def sectors(kind: str, top: int, as_json: bool, limit: int | None, end=None):
    ak = _ak()
    fn = "stock_board_industry_name_em" if kind == "industry" else "stock_board_concept_name_em"
    try:
        names = getattr(ak, fn)()["板块名称"].astype(str).tolist()
    except Exception as e:  # noqa
        sys.exit(f"板块列表获取失败：{e!r}")
    if limit:
        names = names[:limit]
    bench = get_history(resolve("sh000300", "index"), end_date=end)
    k = "sector" if kind == "industry" else "concept"
    rows = []
    for i, n in enumerate(names):
        try:
            r = analyze(get_history({"kind": k, "code": n, "symbol": n, "name": n}, end_date=end), bench)
            rs = r.get("相对强弱", {})
            rows.append({"板块": n, "趋势分": _score(r), "综合判断": r["综合判断"],
                         "中期": r["周期趋势"]["中期"]["趋势"], "短期": r["周期趋势"]["短期"]["趋势"],
                         "周线阶段": r["Weinstein阶段"].get("阶段"), "ADX": r["趋势强度"]["ADX"],
                         "20日超额%": rs.get("20日超额%"), "60日超额%": rs.get("60日超额%")})
        except Exception as e:  # noqa
            print(f"[{i + 1}/{len(names)}] {n} 失败：{str(e)[:80]}", file=sys.stderr)
        time.sleep(0.35)  # 东财限频
    df = pd.DataFrame(rows).sort_values(["趋势分", "60日超额%"], ascending=False)
    up = int(df["综合判断"].str.startswith(("上升趋势", "偏多")).sum())
    dn = int(df["综合判断"].str.startswith(("下降趋势", "偏空")).sum())
    summary = {"板块总数": len(df), "上升/偏多板块": up, "下降/偏空板块": dn,
               "上升/偏多占比%": round(up / max(len(df), 1) * 100, 1),
               "处于第2阶段的板块": int((df["周线阶段"] == 2).sum())}
    if as_json:
        print(json.dumps({"汇总": summary, "最强": df.head(top).to_dict("records"),
                          "最弱": df.tail(top).iloc[::-1].to_dict("records")}, ensure_ascii=False, indent=1))
        return
    print("汇总：", json.dumps(summary, ensure_ascii=False))
    print(f"\n最强 {top}：\n" + df.head(top).to_string(index=False))
    print(f"\n最弱 {top}：\n" + df.tail(top).iloc[::-1].to_string(index=False))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("overview")
    o.add_argument("--json", action="store_true")
    o.add_argument("--date", help="历史回看截止日期")
    s = sub.add_parser("sectors")
    s.add_argument("--kind", choices=["industry", "concept"], default="industry")
    s.add_argument("--top", type=int, default=10)
    s.add_argument("--limit", type=int, help="只扫描前 N 个板块（调试/提速）")
    s.add_argument("--json", action="store_true")
    s.add_argument("--date", help="历史回看截止日期")
    a = p.parse_args()
    if a.cmd == "overview":
        overview(a.json, parse_date(a.date))
    else:
        sectors(a.kind, a.top, a.json, a.limit, parse_date(a.date))
