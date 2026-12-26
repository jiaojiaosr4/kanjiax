# collect_prices.py
# 砍价侠基础版 - 每日价格采集
#
# 从 watchlist.json 读取手动维护的商品清单，并按 collect_keywords.json 的
# 品类关键词自动发现热门商品、写入 watchlist_auto.json，二者并集逐个调用
# 淘宝联盟单品接口查询到手价，写入本地 price_history.sqlite3，用于积累
# 「可比历史价」（至少 3 天）。
#
# 用法：
#   python collect_prices.py                    # 采集清单内全部商品并记录价格
#   python collect_prices.py --dry-run          # 只打印清单与核对状态，不联网、不写库
#   python collect_prices.py --archive-dir history --strict  # 恢复归档并采集
#   python collect_prices.py --db 路径          # 指定数据库文件（测试用）
#   python collect_prices.py --watchlist 路径   # 指定清单文件
#   python collect_prices.py --discover         # 无条件启用关键词自动发现
#   python collect_prices.py --no-discover      # 关闭自动发现（即使带 --archive-dir）
#   python collect_prices.py --max-auto 1000    # 自动采集池总量上限
#
# 自动发现在带 --archive-dir 时默认开启（GitHub Actions 每日采集路径），
# 单次失败的关键词只记录日志并继续，不导致整次采集失败。本脚本不生成、
# 不覆盖 report.html。

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from adapter import TbkAdapter, TbkNoResults, TbkTransientError
from engine import analyze_search_results, filter_relevant_products, read_price
from price_history import (CHINA_TIME, archive_date_prefix, archive_observations,
                           make_observation, restore_recent, save_observation,
                           write_json_atomic)

DEFAULT_KEYWORDS = "collect_keywords.json"
DEFAULT_AUTO_WATCHLIST = "watchlist_auto.json"
DEFAULT_MAX_AUTO = 1000

# 瞬时错误重试：总尝试 3 次，前两次失败后分别等待 2 秒、5 秒。
TRANSIENT_RETRY_ATTEMPTS = 3
TRANSIENT_RETRY_DELAYS = (2, 5)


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


def load_auto_watchlist(path):
    """读取 watchlist_auto.json，结构兼容 watchlist.json 且保留 source_keyword。"""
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
        keyword = str(raw.get("source_keyword") or "").strip()
        if keyword:
            entry["source_keyword"] = keyword
        if entry["item_id"] in seen:
            raise ValueError(f"第 {position} 项的商品 ID 重复")
        seen.add(entry["item_id"])
        entries.append(entry)
    return entries


def load_keywords(path):
    """校验品类关键词配置结构：数组，每项含 keyword 与正整数 limit。"""
    with Path(path).open(encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError(f"{path} 必须是 JSON 数组")
    keywords = []
    for position, raw in enumerate(data, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"第 {position} 项必须是 JSON 对象")
        keyword = str(raw.get("keyword") or "").strip()
        if not keyword:
            raise ValueError(f"第 {position} 项缺少 keyword")
        limit = raw.get("limit", 6)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError(f"第 {position} 项的 limit 应为正整数")
        keywords.append({"keyword": keyword, "limit": limit})
    return keywords


def call_with_transient_retry(call, label):
    """瞬时错误有限重试：总尝试 3 次，间隔 2 秒、5 秒；仍失败抛最后一次错误。"""
    attempt = 0
    while True:
        attempt += 1
        try:
            return call()
        except TbkTransientError as error:
            if attempt >= TRANSIENT_RETRY_ATTEMPTS:
                raise error
            time.sleep(TRANSIENT_RETRY_DELAYS[attempt - 1])
            print(f"{label} 接口瞬时错误，第 {attempt} 次重试：{error}")


def query_item(adapter, item_id):
    """瞬时错误有限重试；无结果按原逻辑 1 秒后复查一次。"""
    try:
        products = call_with_transient_retry(lambda: adapter.item_info(item_id), f"商品 {item_id}")
        if products:
            return products
    except TbkNoResults:
        pass
    print(f"商品 {item_id} 暂无结果，稍后复查一次")
    time.sleep(1)
    products = call_with_transient_retry(lambda: adapter.item_info(item_id), f"商品 {item_id}")
    if not products:
        raise TbkNoResults("淘宝联盟未返回此商品的推广数据")
    return products


def discover_products(adapter, keywords, existing_ids, *, max_total=None):
    """按关键词发现热门商品，返回 (新增条目列表, 每关键词汇总)。

    对每个关键词：搜索 → 相关性过滤配件/无关商品 → 按划算分排序，
    取前 limit 个有有效券后价的商品。任何关键词失败只记录并继续，
    关键词无结果不算失败。指定 max_total 时，新增达到上限即停止后续搜索。
    """
    added = []
    summary = []
    seen = set(existing_ids)
    for item in keywords:
        if max_total is not None and len(added) >= max_total:
            break
        keyword = item["keyword"]
        limit = item["limit"]
        try:
            products = call_with_transient_retry(
                lambda: adapter.search(keyword, page_size=20), f"关键词「{keyword}」")
            kept, filtered = filter_relevant_products(keyword, products)
            ranked = analyze_search_results(keyword, kept)["ranked"]
        except TbkNoResults:
            summary.append({"keyword": keyword, "ok": True, "found": 0, "added": 0})
            print(f"发现阶段：关键词「{keyword}」暂无结果，跳过")
            continue
        except Exception as error:
            summary.append({"keyword": keyword, "ok": False, "found": 0,
                            "added": 0, "error": str(error)})
            print(f"发现阶段：关键词「{keyword}」失败，继续其它关键词：{error}")
            continue
        chosen = 0
        for row in ranked:
            if max_total is not None and len(added) >= max_total:
                break
            product = row["product"]
            item_id = str(product.get("id") or "").strip()
            if not item_id or read_price(product.get("coupon_price")) is None:
                continue
            if item_id in seen:
                continue
            added.append({
                "item_id": item_id,
                "name": str(product.get("name") or "").strip() or item_id,
                "specification": "",
                "eligibility": "",
                "source_keyword": keyword,
            })
            seen.add(item_id)
            chosen += 1
            if chosen >= limit:
                break
        summary.append({"keyword": keyword, "ok": True, "found": len(kept),
                        "filtered": filtered, "added": chosen})
        print(f"发现阶段：关键词「{keyword}」保留 {len(kept)} 件（过滤 {filtered}），新增 {chosen} 件")
    return added, summary


def merge_auto_watchlist(existing, discovered, max_auto):
    """把新发现合并进自动池：保留已有条目原 item_id，去重后按上限截断。"""
    merged = [dict(entry) for entry in existing]
    ids = {entry["item_id"] for entry in merged}
    for entry in discovered:
        if len(merged) >= max_auto:
            break
        if entry["item_id"] in ids:
            continue
        merged.append(entry)
        ids.add(entry["item_id"])
    return merged


def prune_old_archives(history_dir, today=None, retention_days=30, dry_run=False):
    """删除早于 today - (retention_days - 1) 天的归档，保留含 today 的最近 retention_days 天。

    只按文件名里的北京时间日期前缀（如 2026-12-25T151037-224072.json → 2026-12-25）
    判断新旧；无法解析日期前缀的文件不删并打印提示。dry_run=True 时只打印将要
    删除的文件、不真正删除。返回 (删除数, 无法解析日期数)。
    """
    if isinstance(retention_days, bool) or retention_days < 1:
        raise ValueError("retention_days 必须为正整数")
    directory = Path(history_dir)
    if not directory.is_dir():
        return 0, 0
    today = today or datetime.now(CHINA_TIME).date()
    cutoff = today - timedelta(days=retention_days - 1)
    deleted = 0
    unrecognized = 0
    for path in sorted(directory.glob("*.json")):
        prefix = archive_date_prefix(path.name)
        if prefix is None:
            unrecognized += 1
            print(f"无法解析归档日期，保留：{path.name}")
            continue
        if prefix < cutoff:
            if dry_run:
                print(f"[试运行] 将清理过期归档 {path.name}")
            else:
                path.unlink()
                print(f"清理过期归档 {path.name}")
            deleted += 1
    if deleted or unrecognized:
        summary = f"归档清理：删除 {deleted} 个过期文件，保留最近 {retention_days} 天"
        if unrecognized:
            summary += f"，{unrecognized} 个文件无法解析日期已保留"
        print(summary)
    return deleted, unrecognized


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
    parser.add_argument("--discover", action="store_true", help="启用关键词自动发现（即使未指定 --archive-dir）")
    parser.add_argument("--no-discover", action="store_true", help="关闭关键词自动发现")
    parser.add_argument("--keywords", default=DEFAULT_KEYWORDS, metavar="路径", help="品类关键词配置")
    parser.add_argument("--auto-watchlist", default=DEFAULT_AUTO_WATCHLIST, metavar="路径", help="自动采集池 JSON 文件")
    parser.add_argument("--max-auto", type=int, default=DEFAULT_MAX_AUTO, metavar="数量", help="自动采集池总量上限")
    args = parser.parse_args(argv)

    if args.discover and args.no_discover:
        print("--discover 与 --no-discover 不能同时使用", file=sys.stderr)
        return 1
    if args.max_auto < 0:
        print("--max-auto 不能为负数", file=sys.stderr)
        return 1
    discover_enabled = args.discover or (bool(args.archive_dir) and not args.no_discover)

    try:
        watchlist = load_watchlist(args.watchlist)
        auto_path = Path(args.auto_watchlist)
        auto_watchlist = load_auto_watchlist(auto_path) if auto_path.is_file() else []
    except (OSError, ValueError) as error:
        print(f"读取清单失败：{error}", file=sys.stderr)
        return 1

    if not watchlist:
        print("采集清单为空", file=sys.stderr)
        return 1

    keywords = None
    if discover_enabled:
        try:
            keywords = load_keywords(args.keywords)
        except (OSError, ValueError) as error:
            print(f"读取关键词配置失败：{error}", file=sys.stderr)
            return 1

    if args.dry_run:
        print_dry_run(watchlist, args.watchlist)
        if any(bool(row["specification"]) != bool(row["eligibility"]) for row in watchlist):
            print("规格与优惠条件必须同时填写或同时留空", file=sys.stderr)
            return 1
        if auto_watchlist:
            print(f"[试运行] 自动采集池：{args.auto_watchlist}（共 {len(auto_watchlist)} 件，与手动清单去重后合并采集）")
        if discover_enabled:
            planned = sum(item["limit"] for item in keywords)
            remaining = max(0, args.max_auto - len(auto_watchlist))
            print(f"[试运行] 自动发现：{len(keywords)} 个关键词，计划最多新增 {planned} 件，"
                  f"自动池上限 {args.max_auto} 件，现有自动池 {len(auto_watchlist)} 件，"
                  f"距上限还需 {remaining} 件")
        return 0

    adapter = load_adapter()
    if not adapter.configured():
        print("运行失败：淘宝联盟未配置，请设置 TBK_APP_KEY / TBK_APP_SECRET / TBK_ADZONE_ID",
              file=sys.stderr)
        return 1

    if args.archive_dir:
        restore_recent(args.archive_dir, args.db)

    manual_ids = {entry["item_id"] for entry in watchlist}
    if discover_enabled:
        remaining = max(0, args.max_auto - len(auto_watchlist))
        if remaining == 0:
            print(f"自动采集池已达上限 {args.max_auto} 件（现有 {len(auto_watchlist)} 件），跳过发现阶段")
        else:
            auto_ids = {entry["item_id"] for entry in auto_watchlist}
            previous_count = len(auto_watchlist)
            discovered, _summary = discover_products(
                adapter, keywords, manual_ids | auto_ids, max_total=remaining)
            auto_watchlist = merge_auto_watchlist(auto_watchlist, discovered, args.max_auto)
            # 始终落盘，保证 watchlist_auto.json 存在并随归档一起提交；内容未变时 git 不会产生差异。
            write_json_atomic(auto_path, auto_watchlist)
            if len(auto_watchlist) != previous_count:
                print(f"已更新自动采集池 {args.auto_watchlist}：{previous_count} → {len(auto_watchlist)} 件")

    # 采集阶段始终取手动清单与自动池的并集；发现阶段只负责扩充自动池。
    combined = list(watchlist)
    combined.extend(entry for entry in auto_watchlist if entry["item_id"] not in manual_ids)

    results = collect(combined, adapter, args.db)
    observations = [result["observation"] for result in results if result["ok"]]
    succeeded = len(observations)
    failed = len(results) - succeeded
    if args.archive_dir and observations:
        path = archive_observations(args.archive_dir, observations)
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"archive_name={path.name}", file=output)
        print(f"已归档 {succeeded} 件至 {path}")
        # 本次归档已写出（无论是否部分失败），清理 30 天前的过期归档；
        # 本次新归档是今天，日期前缀必然落在保留窗口内，不会被误删。
        prune_old_archives(args.archive_dir)
    print(f"采集完成：成功 {succeeded} 件，失败 {failed} 件")
    if args.archive_dir and failed:
        suggest_replacements(results, adapter)
    if not succeeded or (args.strict and failed):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
