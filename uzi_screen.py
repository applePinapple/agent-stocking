"""uzi 每日观察榜（修补版启动器）。

    python uzi_screen.py                      # A 股；13:00 前按午盘，之后按收盘
    python uzi_screen.py --mode close         # 指定收盘模式
    python uzi_screen.py --markets A,H        # 加上港股
    python uzi_screen.py --no-track           # 不写入 uzi 观察账本（测试用）
    python uzi_screen.py --probe              # 只拉行情横截面，看数据源通不通

直接跑 `run.py --screen daily` 有四个问题，这里在运行时补上，不改 uzi 的代码
（.claude/skills/uzi 按 使用说明.md 第 6 节整体替换更新，改了会被覆盖）：

1. 全市场行情只来自东财 push2（stock_zh_a_spot_em），一限流就 0 只入榜。
   改用腾讯 qt 批量行情，按代码段枚举（交易所官网的代码表也常超时）。
2. 逐股补数据时，公告和龙虎榜模块都先调 data_sources.fetch_basic，它依次试
   东财、雪球、baostock，都带重试且没有超时，一只卡住整个任务就挂住。
   改成直接用本次行情快照里的名称和行业；另外给每只股票的补数据加 90 秒上限。
3. 巨潮公告查询只传了股票代码，没带 orgId，永远返回 0 条。补上 orgId。
4. 龙虎榜记录的日期字段叫“上榜日”，筛选代码读的是 date/上榜日期，
   所有历史龙虎榜都被当成“时间无法核验”丢掉。补一个 ISO 格式的 date。

其余流程（行业映射、评委规则、打分、HTML 报告、观察账本）都是 uzi 原代码。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent
UZI_SCRIPTS = ROOT / ".claude" / "skills" / "uzi" / "skills" / "deep-analysis" / "scripts"
TZ = ZoneInfo("Asia/Shanghai")
UA = {"User-Agent": "Mozilla/5.0"}

# A 股代码段：沪主板、科创板、深主板/中小板、创业板、北交所（920 新代码）
A_CODE_RANGES = [(600000, 606000), (688000, 690000), (1, 4000), (300000, 303000), (920000, 921000)]
# 港股 00001-09999 覆盖正股和 ETF；窝轮、牛熊证是 10000 以上的 5 位代码
H_CODE_RANGE = (1, 10000)
BATCH = 80

SNAPSHOT_BY_CODE: dict = {}
_ORGID: dict = {}


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _a_prefix(code: str) -> str:
    if code.startswith(("4", "8", "92")):
        return "bj"
    if code.startswith(("5", "6", "9")):
        return "sh"
    return "sz"


def _tencent_batches(symbols: list[str]):
    """逐批请求腾讯行情，返回每只的 ~ 分隔字段。无效代码（v_pv_none_match）自动跳过。

    失败的批次放到最后再补拉一轮；仍失败就打印缺了多少个代码。缺票会改变板块宽度和
    板块内排名，所以不能静默跳过。"""
    def fetch(q: str, attempts: int):
        for attempt in range(attempts):
            try:
                return requests.get(f"http://qt.gtimg.cn/q={q}", headers=UA, timeout=10).content.decode("gbk", "replace")
            except requests.RequestException:
                time.sleep(1 + attempt)
        return None

    def parse(text: str):
        for line in text.split(";"):
            if '="' in line:
                yield line.split('="', 1)[1].rstrip('"\n\r ').split("~")

    failed = []
    for i in range(0, len(symbols), BATCH):
        batch = symbols[i:i + BATCH]
        text = fetch(",".join(batch), 3)
        if text is None:
            failed.append(batch)
        else:
            yield from parse(text)
        time.sleep(0.05)
    if failed:
        time.sleep(5)
        still = []
        for batch in failed:
            text = fetch(",".join(batch), 4)
            if text is None:
                still.append(batch)
            else:
                yield from parse(text)
        recovered = len(failed) - len(still)
        msg = f"[行情] {len(failed)} 批请求失败，补拉成功 {recovered} 批"
        if still:
            msg += f"；仍缺 {sum(len(b) for b in still)} 个代码（含无效代码），板块排名可能有偏差"
        print(msg, flush=True)


def a_universe_frame() -> pd.DataFrame:
    today = datetime.now(TZ).date()
    codes = [f"{n:06d}" for lo, hi in A_CODE_RANGES for n in range(lo, hi)]
    rows = []
    for f in _tencent_batches([_a_prefix(c) + c for c in codes]):
        if len(f) < 50:
            continue
        try:
            at = datetime.strptime(f[30], "%Y%m%d%H%M%S").replace(tzinfo=TZ)
        except ValueError:
            continue
        if at.date() != today:  # 停牌或报价不是今天的
            continue
        amount_wan = _f(f[37])
        rows.append({
            "代码": f[2], "名称": f[1], "最新价": _f(f[3]), "昨收": _f(f[4]), "今开": _f(f[5]),
            "涨跌幅": _f(f[32]), "最高": _f(f[33]), "最低": _f(f[34]),
            "成交额": amount_wan * 1e4 if amount_wan is not None else None,  # 腾讯 A 股单位是万元
            "换手率": _f(f[38]), "量比": _f(f[49]),
            "总市值": (_f(f[45]) or 0) * 1e8 or None,  # 亿元
            "_at": at.isoformat(timespec="seconds"),
        })
    return pd.DataFrame(rows)


def h_universe_frame() -> pd.DataFrame:
    today = datetime.now(TZ).date()
    rows = []
    for f in _tencent_batches([f"hk{n:05d}" for n in range(*H_CODE_RANGE)]):
        if len(f) < 46:
            continue
        try:
            at = datetime.strptime(f[30], "%Y/%m/%d %H:%M:%S").replace(tzinfo=TZ)
        except ValueError:
            continue
        if at.date() != today:
            continue
        rows.append({
            "代码": f[2], "名称": f[1], "最新价": _f(f[3]), "昨收": _f(f[4]), "今开": _f(f[5]),
            "涨跌幅": _f(f[32]), "最高": _f(f[33]), "最低": _f(f[34]),
            "成交额": _f(f[37]),  # 港元
            "总市值": (_f(f[45]) or 0) * 1e8 or None,
            "_at": at.isoformat(timespec="seconds"),
        })
    return pd.DataFrame(rows)


def make_universe_fetcher(universe_mod):
    """替换 runner.fetch_market_universe：东财 push2 → 腾讯 qt。"""
    def fetch_market_universe(market: str):
        market = market.upper()
        if market == "A":
            df, source = a_universe_frame(), "tencent:qt_batch"
        elif market == "H":
            df, source = h_universe_frame(), "tencent:qt_batch_hk"
        else:
            raise ValueError(f"only A/H supported, got {market!r}")
        out = []
        if not df.empty:
            for at, part in df.groupby("_at"):  # 每只股票保留自己的报价时间
                out.extend(universe_mod.normalize_universe_frame(part, market, at, source))
        SNAPSHOT_BY_CODE.update({s.code: s for s in out})
        return out
    return fetch_market_universe


def patch_fetch_basic():
    """fetch_basic 只给公告和龙虎榜模块提供名称、行业，改用本次快照。
    快照对象和 runner 共用，fetch_industries 补上的行业在补数据前已经写进去。"""
    from lib import data_sources as ds

    def fetch_basic(ti):
        s = SNAPSHOT_BY_CODE.get(ti.full)
        if s is None:
            return {"code": ti.full}
        industry = s.industry if s.industry and s.industry != "未分类" else None
        return {k: v for k, v in {"code": ti.full, "name": s.name, "industry": industry,
                                  "price": s.price, "change_pct": s.change_pct,
                                  "_fallback_snap": "screen-snapshot"}.items() if v is not None}

    ds.fetch_basic = fetch_basic


def patch_cninfo():
    """巨潮 hisAnnouncement/query 需要 stock=<代码>,<orgId>，否则返回 0 条。"""
    import fetch_events

    h = {"User-Agent": "Mozilla/5.0", "Accept": "application/json",
         "Origin": "http://www.cninfo.com.cn",
         "Referer": "http://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search"}
    cache = UZI_SCRIPTS / ".cache" / "_daily_screen" / "cninfo_orgid.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < 7 * 86400:
        _ORGID.update(json.loads(cache.read_text(encoding="utf-8")))
    else:
        payload, last = None, None
        for attempt in range(4):
            try:
                payload = requests.get("http://www.cninfo.com.cn/new/data/szse_stock.json", headers=h, timeout=30).json()
                break
            except (requests.RequestException, ValueError) as exc:
                last = exc
                time.sleep(2 * (attempt + 1))
        if payload is None:
            print(f"[cninfo] orgId 对照表下载失败，公告会缺失：{type(last).__name__}", flush=True)
            return
        _ORGID.update({x["code"]: x["orgId"] for x in payload.get("stockList", []) if x.get("code") and x.get("orgId")})
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(_ORGID, ensure_ascii=False), encoding="utf-8")
    print(f"[cninfo] orgId 对照表 {len(_ORGID)} 只", flush=True)

    def _cninfo_direct_api(code: str, page_size: int = 30, timeout: int = 15) -> list[dict]:
        org = _ORGID.get(code)
        if not org:
            return []
        column = "szse" if code.startswith(("0", "3")) else "sse" if code.startswith("6") else "bse"
        form = {"pageNum": 1, "pageSize": page_size, "column": column, "tabName": "fulltext",
                "plate": "", "stock": f"{code},{org}", "searchkey": "", "secid": "", "category": "",
                "trade": "", "seDate": "", "sortName": "", "sortType": "", "isHLtitle": "true"}
        try:
            r = requests.post("http://www.cninfo.com.cn/new/hisAnnouncement/query", data=form, headers=h, timeout=timeout)
            if r.status_code != 200:
                return []
            data = r.json()
        except (requests.RequestException, ValueError):
            return []
        rows = []
        for a in (data.get("announcements") or [])[:page_size]:
            if str(a.get("secCode", "")) != code:
                continue
            ts = a.get("announcementTime") or 0
            try:
                date_str = datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d") if ts else ""
            except (TypeError, ValueError, OSError):
                date_str = ""
            url = a.get("adjunctUrl") or ""
            if url and not url.startswith("http"):
                url = f"http://static.cninfo.com.cn/{url.lstrip('/')}"
            rows.append({"date": date_str, "title": str(a.get("announcementTitle", "")), "url": url,
                         "type": "cninfo 公告", "stock_code": code, "issuer_verified": True})
        return rows

    fetch_events._cninfo_direct_api = _cninfo_direct_api


def patch_lhb_dates():
    """龙虎榜席位记录的日期在“上榜日”（YYYYMMDD），补一个 ISO 的 date 字段。"""
    import fetch_lhb

    original = fetch_lhb.main

    def main(ticker):
        payload = original(ticker)
        data = payload.get("data") if isinstance(payload, dict) else None
        for rec in (data or {}).get("lhb_records") or []:
            raw = str(rec.get("上榜日") or "") if isinstance(rec, dict) else ""
            if raw and not rec.get("date") and len(raw) == 8 and raw.isdigit():
                rec["date"] = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
        return payload

    fetch_lhb.main = main


def patch_enrich_timeout(runner, limit: float):
    """runner 的逐股补数据没有超时；超过 limit 秒记为数据缺口，继续下一只。"""
    original = runner._enrich_candidate

    def bounded(stock):
        box = {}

        def work():
            try:
                box["result"] = original(stock)
            except Exception as exc:
                box["result"] = ([], [f"enrichment:{type(exc).__name__}"])

        t0 = time.time()
        th = threading.Thread(target=work, daemon=True, name=f"enrich-{stock.code}")
        th.start()
        th.join(limit)
        if "result" not in box:
            print(f"[补数据] {stock.code} {stock.name} 超时 {limit:.0f}s", flush=True)
            return [], ["enrichment:Timeout"]
        ev, gaps = box["result"]
        print(f"[补数据] {stock.code} {stock.name} {time.time() - t0:.0f}s 证据 {len(ev)} 条", flush=True)
        return box["result"]

    runner._enrich_candidate = bounded


def main():
    ap = argparse.ArgumentParser(description="uzi 每日观察榜（腾讯行情 + 修补版补数据）")
    ap.add_argument("--mode", choices=("noon", "close"), default=None, help="默认 13:00 前 noon，之后 close")
    ap.add_argument("--markets", default="A", help="A、H 或 A,H；默认只跑 A 股")
    ap.add_argument("--top", type=int, default=10, help="入榜上限 1-10，不是配额")
    ap.add_argument("--min-turnover", type=float, default=2e8, help="最低成交额（本币），不低于 2 亿")
    ap.add_argument("--enrich-timeout", type=float, default=90, help="单只股票补数据的秒数上限")
    ap.add_argument("--no-track", action="store_true", help="不写入 uzi 观察账本")
    ap.add_argument("--output", type=Path, default=None, help="报告目录；默认 uzi 的 reports/screens/<日期>/<报告ID>/")
    ap.add_argument("--probe", action="store_true", help="只拉行情横截面并打印涨幅前 5")
    ap.add_argument("--debug-stacks", type=Path, default=None, help="每 60 秒把线程调用栈写到这个文件")
    args = ap.parse_args()

    markets = tuple(dict.fromkeys(m.strip().upper() for m in args.markets.split(",") if m.strip()))
    mode = args.mode or ("noon" if datetime.now(TZ).hour < 13 else "close")

    sys.path.insert(0, str(UZI_SCRIPTS))
    os.chdir(UZI_SCRIPTS)  # uzi 的模块用相对路径找缓存和资源
    from lib.daily_screen import runner, sources, universe

    fetch = make_universe_fetcher(universe)
    if args.probe:
        for m in markets:
            t0 = time.time()
            stocks = fetch(m)
            liquid = [s for s in stocks if s.amount >= args.min_turnover]
            print(f"{m}: {len(stocks)} 只有今日报价，成交额达标 {len(liquid)} 只，用时 {time.time() - t0:.0f}s")
            for s in sorted(liquid, key=lambda s: s.change_pct, reverse=True)[:5]:
                print(f"  {s.code} {s.name} {s.change_pct:+.2f}% 成交额 {s.amount / 1e8:.1f} 亿")
        return

    if args.debug_stacks:
        import faulthandler
        faulthandler.dump_traceback_later(60, repeat=True, file=open(args.debug_stacks, "w", encoding="utf-8"))

    runner.fetch_market_universe = fetch
    patch_enrich_timeout(runner, args.enrich_timeout)
    patch_fetch_basic()
    patch_cninfo()
    patch_lhb_dates()
    # 东财个股报价/分钟线只作腾讯失败后的备用；限流时会延长封禁，直接让它快速失败。
    sources.QUOTE = sources.MINUTES = "http://127.0.0.1:9/"

    print(f"[开始] {datetime.now(TZ):%H:%M:%S} mode={mode} markets={','.join(markets)}（拉全市场行情约 6 分钟）", flush=True)
    report = runner.run_daily_screen(
        mode=mode, markets=markets, top_n=args.top, min_turnover_local=args.min_turnover,
        enrich=True, track=not args.no_track, output_root=args.output,
    )
    print(json.dumps({
        "report_id": report["report_id"],
        "picks": len(report["picks"]),
        "report_path": report["report_path"],
        "market_errors": report["market_errors"],
        "universe_stats": report["universe_stats"],
        "industry_sources": report["data_quality"].get("industry_sources"),
    }, ensure_ascii=False, indent=2, default=str))
    for i, p in enumerate(report["picks"], 1):
        s = p["snapshot"]
        print(f"{i:>2}. {s['code']} {s['name']} {s['change_pct']:+.2f}% 成交额 {s['amount'] / 1e8:.1f} 亿 "
              f"| {s.get('industry')} 行业第 {p['theme_rank']} 板块内第 {p['leader_rank']} "
              f"| 评分 {p['research_confidence']} {p['action']}")


if __name__ == "__main__":
    main()
