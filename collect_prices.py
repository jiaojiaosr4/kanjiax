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
import sys
from pathlib import Path

from adapter import TbkAdapter
from price_history import record_price


def load_watchlist(path):
    """读取采集清单，规整为字段齐全的条目列表（缺少 item_id 的跳过）。"""
    with Path(path).open(encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError(f"{path} 必须是 JSON 数组")
    entries = []
    for raw in data:
        if not isinstance(raw, dict):
            continue
        entry = {
            "item_id": str(raw.get("item_id") or "").strip(),
            "name": str(raw.get("name") or "").strip(),
            "specification": str(raw.get("specification") or "").strip(),
            "eligibility": str(raw.get("eligibility") or "").strip(),
        }
        if entry["item_id"]:
            entries.append(entry)
    return entries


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
            if not specification or not eligibility:
                print(f"未核对规格/条件，今日记录不计入可比序列：{label}")
            products = adapter.item_info(item_id)
            if not products:
                raise RuntimeError("淘宝联盟未返回此商品的推广数据")
            history = record_price(products[0], specification=specification,
                                   eligibility=eligibility, database=database)
            results.append({"item_id": item_id, "name": name, "ok": True,
                            "history": len(history)})
            print(f"已记录 {label}，同条件可比记录 {len(history)} 条")
        except Exception as error:
            results.append({"item_id": item_id, "name": name, "ok": False,
                            "history": 0, "error": str(error)})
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


def main(argv=None):
    parser = argparse.ArgumentParser(description="砍价侠 - 每日价格采集")
    parser.add_argument("--dry-run", action="store_true", help="只打印清单与核对状态，不联网、不写库")
    parser.add_argument("--db", default="price_history.sqlite3", metavar="路径", help="价格记录数据库文件")
    parser.add_argument("--watchlist", default="watchlist.json", metavar="路径", help="采集清单 JSON 文件")
    args = parser.parse_args(argv)

    try:
        watchlist = load_watchlist(args.watchlist)
    except (OSError, ValueError) as error:
        print(f"读取清单失败：{error}", file=sys.stderr)
        return 1

    if args.dry_run:
        print_dry_run(watchlist, args.watchlist)
        return 0

    adapter = load_adapter()
    if not adapter.configured():
        print("运行失败：淘宝联盟未配置，请设置 TBK_APP_KEY / TBK_APP_SECRET / TBK_ADZONE_ID",
              file=sys.stderr)
        return 1

    results = collect(watchlist, adapter, args.db)
    succeeded = sum(1 for result in results if result["ok"])
    failed = len(results) - succeeded
    print(f"采集完成：成功 {succeeded} 件，失败 {failed} 件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
