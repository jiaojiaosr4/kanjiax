"""保存淘宝联盟单品接口返回的本地价格记录。"""

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from engine import read_price


CHINA_TIME = timezone(timedelta(hours=8))


def _ensure_schema(connection):
    columns = {row[1] for row in connection.execute("PRAGMA table_info(price_observations)")}
    legacy = bool(columns) and "price_context" not in columns
    if legacy:
        connection.execute("ALTER TABLE price_observations RENAME TO legacy_price_observations")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS price_observations (
            platform TEXT NOT NULL,
            item_id TEXT NOT NULL,
            price_context TEXT NOT NULL,
            day TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            listed_price REAL,
            checkout_price REAL NOT NULL,
            promotions TEXT NOT NULL,
            PRIMARY KEY (platform, item_id, price_context, day)
        )
    """)
    if legacy:
        connection.execute("""
            INSERT INTO price_observations
            SELECT platform, item_id, '', day, observed_at,
                   listed_price, checkout_price, promotions
            FROM legacy_price_observations
        """)
        connection.execute("DROP TABLE legacy_price_observations")


def make_observation(product, *, specification="", eligibility="", observed_at=None):
    """只提取可归档的报价字段，保留核对规格和优惠时所需的接口原文。"""
    item_id = str(product.get("id") or "").strip()
    checkout = read_price(product.get("coupon_price"))
    if not item_id:
        raise ValueError("缺少商品 ID")
    if checkout is None:
        raise ValueError("缺少有效到手价")
    now = (observed_at or datetime.now(CHINA_TIME)).astimezone(CHINA_TIME)
    specification, eligibility = specification.strip(), eligibility.strip()
    if bool(specification) != bool(eligibility):
        raise ValueError("记录可比历史价时需同时核对规格和优惠条件")
    promotions = sorted({
        text.strip() for text in product.get("promotions") or []
        if isinstance(text, str) and text.strip()
    })
    return {
        "platform": product["platform"],
        "item_id": item_id,
        "response_id": product.get("response_id", item_id),
        "title": product.get("name", ""),
        "observed_at": now.isoformat(),
        "listed_price": read_price(product.get("price")),
        "checkout_price": checkout,
        "price_source": product.get("price_source") or "",
        "promotions": promotions,
        "specification": specification,
        "eligibility": eligibility,
        "review_status": "清单已核对" if specification else "待核对规格和优惠资格",
    }


def _upsert(connection, observation):
    day = datetime.fromisoformat(observation["observed_at"]).astimezone(CHINA_TIME).date()
    specification = observation["specification"]
    eligibility = observation["eligibility"]
    promotions = observation["promotions"]
    if bool(specification) != bool(eligibility) or not read_price(observation["checkout_price"]):
        raise ValueError("价格记录缺少有效到手价或核对信息不完整")
    price_context = (
        json.dumps([specification, eligibility, observation["price_source"], promotions],
                   ensure_ascii=False)
        if specification else ""
    )
    key = (observation["platform"], observation["item_id"], price_context)
    cursor = connection.execute("""
        INSERT INTO price_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (platform, item_id, price_context, day) DO UPDATE SET
            observed_at = excluded.observed_at,
            listed_price = excluded.listed_price,
            checkout_price = excluded.checkout_price,
            promotions = excluded.promotions
        WHERE excluded.observed_at >= price_observations.observed_at
    """, (*key, day.isoformat(), observation["observed_at"], observation["listed_price"],
          observation["checkout_price"], json.dumps(promotions, ensure_ascii=False)))
    return key, day, cursor.rowcount


def save_observation(observation, database, *, require_write=True):
    """返回同一条件近 30 天的记录。定时采集要求本次写入生效。"""

    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        _ensure_schema(connection)
        key, day, written = _upsert(connection, observation)
        if require_write and not written:
            raise ValueError("已有更新的报价，本次未写入")
        start = day - timedelta(days=29)
        rows = connection.execute("""
            SELECT day, checkout_price FROM price_observations
            WHERE platform = ? AND item_id = ? AND price_context = ? AND day BETWEEN ? AND ?
            ORDER BY day
        """, (*key, start.isoformat(), day.isoformat())).fetchall()
    return [{"date": day, "price": price} for day, price in rows]


def record_price(product, *, specification="", eligibility="",
                 database="price_history.sqlite3", observed_at=None):
    """单品报告允许价格缺失，也可查看已保存的较新记录。"""
    if not product.get("id") or read_price(product.get("coupon_price")) is None:
        return []
    observation = make_observation(product, specification=specification,
                                   eligibility=eligibility, observed_at=observed_at)
    return save_observation(observation, database, require_write=False)


def write_json_atomic(target, data):
    """仅在文件完整写入后替换清单或发布报价。"""
    stream = NamedTemporaryFile(dir=target.parent, mode="w", encoding="utf-8", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def archive_date_prefix(name):
    """从归档文件名解析北京时间日期前缀（如 2026-12-25T151037-224072.json → 2026-12-25）。

    无法解析时返回 None，由调用方决定如何处理（清理时保留、读取时照旧读取）。
    """
    try:
        return date.fromisoformat(Path(name).stem.split("T", 1)[0])
    except (ValueError, IndexError):
        return None


def archive_observations(directory, observations):
    """每批成功报价写入独立的 JSON，重跑时保留之前的批次。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(CHINA_TIME).strftime("%Y-%m-%dT%H%M%S-%f")
    target = directory / f"{stamp}.json"
    write_json_atomic(target, observations)
    return target


def restore_recent(directory, database):
    """Actions 运行机每次从空库开始，按北京时间恢复最近 30 天的批次。"""
    today = datetime.now(CHINA_TIME).date()
    directory = Path(directory)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        _ensure_schema(connection)
        for offset in range(30):
            day = today - timedelta(days=offset)
            for path in directory.glob(f"{day.isoformat()}T*.json"):
                observations = json.loads(path.read_text(encoding="utf-8"))
                for observation in observations:
                    _upsert(connection, observation)


def reference_history(directory, item_id, *, response_id=None, today=None):
    """从归档读取同一商品近 30 天的每日报价。未核对规格和优惠资格，只作参考。

    商品动态 ID 每次可能不同，归档同时保存清单 item_id 与接口返回的
    response_id。查询时任一 ID（清单 ID、搜索返回 ID 或历史 response_id）
    命中归档行的 item_id 或 response_id 即视为同一商品，命中率最大化。
    """
    today = today or datetime.now(CHINA_TIME).date()
    start = today - timedelta(days=29)
    aliases = {item_id}
    if response_id:
        aliases.add(response_id)
    latest = {}
    for path in Path(directory).glob("*.json"):
        prefix = archive_date_prefix(path.name)
        if prefix is not None and prefix < start:
            continue  # 文件名日期前缀早于 30 天窗口，整批跳过；解析不了的文件照旧读取
        try:
            for row in json.loads(path.read_text(encoding="utf-8")):
                observed = datetime.fromisoformat(row["observed_at"]).astimezone(CHINA_TIME)
                price = read_price(row["checkout_price"])
                day = observed.date()
                matches = (row["item_id"] == item_id
                           or (bool(response_id) and row["item_id"] == response_id)
                           or row.get("response_id") in aliases)
                if (matches and price and start <= day <= today
                        and (day not in latest or observed > latest[day][0])):
                    latest[day] = (observed, price)
        except (OSError, ValueError, KeyError, TypeError):
            continue  # 单个损坏的归档不影响查询
    return [{"date": day.isoformat(), "price": latest[day][1]} for day in sorted(latest)]
