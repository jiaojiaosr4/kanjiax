# collect_prices.py
# 砍价侠基础版 - 每日价格采集
#
# 从 watchlist.json 读取商品清单，逐个调用淘宝联盟单品接口查询到手价，
# 写入本地 price_history.sqlite3，用于积累「可比历史价」（至少 3 天）。
#
# 用法：
#   python collect_prices.py                    # 采集清单内全部商品并记录价格
#   python collect_prices.py --dry-run          # 只打印清单与核对状态，不联网、不写库
#   python collect_prices.py --db 路径          # 指定数据库文件（测试用）
#   python collect_prices.py --watchlist 路径   # 指定清单文件
#
# 本脚本不生成、不覆盖 report.html。

import argparse
import json
import os
import sys
import time
from pathlib import Path

from adapter import TbkAdapter, TbkNoResults
from price_history import archive_observations, make_observation, restore_recent, save_observation


def load_watchlist(path):
    """清单错误应明确报告，避免静默漏采或重复计数。"""
    with Path(path).open(encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError(f"{path} 必须是 JSON 数组")
    entries = []
    seen = set()
    for position, raw in enumerate(data, 1):
        if not isinstance(raw, dict) or not str(raw.get("item_id") or "").strip():
            raise ValueError(f"第 {position} 项缺少商品 ID")
        for field in ("specification", "eligibility"):
            if not isinstance(raw.get(field, ""), str):
                raise ValueError(f"第 {position} 项的 {field} 应为文本")
        entry = {
            "item_id": str(raw.get("item_id") or "").strip(),
            "name": str(raw.get("name") or "").strip(),
            "specification": str(raw.get("specification") or "").strip(),
            "eligibility": str(raw.get("eligibility") or "").strip(),
        }
        if entry["item_id"] in seen:
            raise ValueError(f"第 {position} 项的商品 ID 重复")
        seen.add(entry["item_id"])
        entries.append(entry)
    return entries


def query_item(adapter, item_id):
    """只对无结果的单品复查一次，网络重试由 net.py 处理。"""
    try:
        products = adapter.item_info(item_id)
        if products:
            return products
    except TbkNoResults:
        pass
    print(f"商品 {item_id} 暂无结果，稍后复查一次")
    time.sleep(1)
    products = adapter.item_info(item_id)
    if not products:
        raise TbkNoResults("淘宝联盟未返回此商品的推广数据")
    return products


def collect(watchlist, adapter, database):
    """逐个查询并记录价格，单个失败不影响其余商品，返回每个商品的结果。"""
    results = []
    for entry in watchlist:
        item_id = entry["item_id"]
        name = entry["name"] or item_id
        specification = entry["specification"]
        eligibility = entry["eligibility"]
        label = f"{name}（{item_id}）"
        try:
            if bool(specification) != bool(eligibility):
                raise ValueError("规格与优惠条件必须同时填写或同时留空")
            products = query_item(adapter, item_id)
            matches = [p for p in products if str(p.get("id") or "").strip() == item_id]
            if len(matches) != 1:
                raise ValueError("接口未返回唯一匹配的商品 ID，已跳过")
            observation = make_observation(matches[0], specification=specification,
                                           eligibility=eligibility)
            history = save_observation(observation, database)
            comparable_days = len(history) if specification else 0
            results.append({"item_id": item_id, "name": name, "ok": True,
                            "history": comparable_days, "observation": observation})
            status = (f"同条件可比 {comparable_days} 天" if specification
                      else "规格及优惠资格待核对，仅保存报价")
            print(f"已记录 {label}，到手价 ¥{observation['checkout_price']:.2f}，{status}")
        except Exception as error:
            results.append({"item_id": item_id, "name": name, "ok": False,
                            "history": 0, "error": str(error),
                            "no_results": isinstance(error, TbkNoResults)})
            print(f"采集失败 {label}：{error}")
    return results


def print_dry_run(watchlist, source):
    """打印将要采集的商品与核对状态，不联网、不写库。"""
    print(f"[试运行] 未联网、未写库。清单：{source}（共 {len(watchlist)} 件）")
    for i, entry in enumerate(watchlist, 1):
        confirmed = bool(entry["specification"] and entry["eligibility"])
        status = "已核对规格/条件" if confirmed else "未核对规格/条件（今日记录不计入可比序列）"
        print(f"{i:>2}. {entry['name'] or entry['item_id']}（{entry['item_id']}）——{status}")


def load_adapter():
    return TbkAdapter.load()


def suggest_replacements(results, adapter):
    """仅为无结果的清单项列出候选，保留原失败状态和商品历史。"""
    for result in results:
        if not result.get("no_results") or result["name"] == result["item_id"]:
            continue
        keyword = result["name"].split()[0]
        try:
            candidates = adapter.search(keyword, page_size=5)
        except (OSError, RuntimeError, ValueError) as error:
            print(f"查询替换候选失败：{error}")
            continue
        for product in candidates:
            if product.get("id") and product.get("coupon_price"):
                print(f"待核对候选（{keyword}）：{product['name']}（{product['id']}）")


def main(argv=None):
    parser = argparse.ArgumentParser(description="砍价侠 - 每日价格采集")
    parser.add_argument("--dry-run", action="store_true", help="只打印清单与核对状态，不联网、不写库")
    parser.add_argument("--db", default="price_history.sqlite3", metavar="路径", help="价格记录数据库文件")
    parser.add_argument("--watchlist", default="watchlist.json", metavar="路径", help="采集清单 JSON 文件")
    parser.add_argument("--archive-dir", type=Path, help="恢复近 30 天的归档，并保存本次成功报价")
    parser.add_argument("--strict", action="store_true", help="部分失败也以非零状态退出，保留成功报价")
    args = parser.parse_args(argv)

    try:
        watchlist = load_watchlist(args.watchlist)
    except (OSError, ValueError) as error:
        print(f"读取清单失败：{error}", file=sys.stderr)
        return 1

    if not watchlist:
        print("采集清单为空", file=sys.stderr)
        return 1
    if args.dry_run:
        print_dry_run(watchlist, args.watchlist)
        if any(bool(row["specification"]) != bool(row["eligibility"]) for row in watchlist):
            print("规格与优惠条件必须同时填写或同时留空", file=sys.stderr)
            return 1
        return 0

    adapter = load_adapter()
    if not adapter.configured():
        print("运行失败：淘宝联盟未配置，请设置 TBK_APP_KEY / TBK_APP_SECRET / TBK_ADZONE_ID",
              file=sys.stderr)
        return 1

    if args.archive_dir:
        restore_recent(args.archive_dir, args.db)
    results = collect(watchlist, adapter, args.db)
    observations = [result["observation"] for result in results if result["ok"]]
    succeeded = len(observations)
    failed = len(results) - succeeded
    if args.archive_dir and observations:
        path = archive_observations(args.archive_dir, observations)
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"archive_name={path.name}", file=output)
        print(f"已归档 {succeeded} 件至 {path}")
    print(f"采集完成：成功 {succeeded} 件，失败 {failed} 件")
    if args.archive_dir and failed:
        suggest_replacements(results, adapter)
    if not succeeded or (args.strict and failed):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
