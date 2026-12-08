import importlib.util
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime

from astrbot.api import logger

# 与 migrations/001_initial_schema.py 中的 SCHEMA_MARK 保持一致
SCHEMA_MARK = "fishing-1.0.1"


def get_current_version(cursor: sqlite3.Cursor) -> int:
    """获取当前数据库的版本号。"""
    try:
        cursor.execute("SELECT version FROM schema_version")
        result = cursor.fetchone()
        return result[0] if result else 0
    except sqlite3.OperationalError:
        return 0


def set_version(cursor: sqlite3.Cursor, version: int):
    """设置数据库的版本号。"""
    cursor.execute("UPDATE schema_version SET version = ?", (version,))


# 1.0.0 的结构标记。1.0.1 删掉了称号、成就、逐条钓鱼与抽卡记录和高级货币，启动时自动升级
SCHEMA_MARK_1_0_0 = "fishing-1.0"


def _schema_marker(conn: sqlite3.Connection):
    """返回 (是否空库, 结构标记)。"""
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if not tables - {"schema_version"}:
        return True, None
    marker = conn.execute("SELECT value FROM db_meta WHERE key = 'schema'").fetchone() if "db_meta" in tables else None
    return False, marker[0] if marker else None


def _check_schema(conn: sqlite3.Connection) -> None:
    empty, marker = _schema_marker(conn)
    if empty or marker == SCHEMA_MARK:
        return
    raise RuntimeError(
        "钓鱼数据库结构与当前插件不兼容（可能来自 1.0.0 之前的旧版插件），"
        "请把 data/plugin_data/astrbot_plugin_fishing/fish.db 移走后重启，插件会新建数据库。"
    )


def _backup_database(db_path: str, label: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    backup_path = f"{db_path}.bak-{label}-{stamp}"
    with closing(sqlite3.connect(db_path)) as src, closing(sqlite3.connect(backup_path)) as dst:
        src.backup(dst)
    return backup_path


def _drop_column(cursor: sqlite3.Cursor, table: str, column: str) -> None:
    columns = {row[1] for row in cursor.execute(f"PRAGMA table_info({table})")}
    if column in columns:
        cursor.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def _upgrade_from_1_0_0(cursor: sqlite3.Cursor) -> None:
    """把 1.0.0 的库升级成 1.0.1 结构，玩家的金币、库存、装备和图鉴都保留。"""
    tables = {row[0] for row in cursor.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    # 每日补给只保留最近领取日期
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS daily_supply_claims (
            user_id TEXT NOT NULL,
            gacha_pool_id INTEGER NOT NULL,
            claim_date TEXT NOT NULL,
            PRIMARY KEY (user_id, gacha_pool_id),
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE,
            FOREIGN KEY (gacha_pool_id) REFERENCES gacha_pools(gacha_pool_id) ON DELETE CASCADE
        )
        """
    )
    if "gacha_records" in tables:
        cursor.execute(
            """
            INSERT OR REPLACE INTO daily_supply_claims (user_id, gacha_pool_id, claim_date)
            SELECT r.user_id, r.gacha_pool_id, MAX(date(r.timestamp))
            FROM gacha_records r JOIN gacha_pools p ON p.gacha_pool_id = r.gacha_pool_id
            WHERE p.cost_coins = 0 AND COALESCE(p.cost_premium_currency, 0) = 0
              AND r.user_id IN (SELECT user_id FROM users)
            GROUP BY r.user_id, r.gacha_pool_id
            """
        )

    # 高级货币已删除：只收高级货币的卡池删掉（否则会被当成每日免费池），
    # 用高级货币标价的商店商品先下架，由管理员重新定价
    pool_columns = {row[1] for row in cursor.execute("PRAGMA table_info(gacha_pools)")}
    if "cost_premium_currency" in pool_columns:
        premium_pools = [
            row[0] for row in cursor.execute(
                "SELECT gacha_pool_id FROM gacha_pools WHERE cost_premium_currency > 0 AND cost_coins = 0"
            )
        ]
        for pool_id in premium_pools:
            cursor.execute("DELETE FROM gacha_pool_items WHERE gacha_pool_id = ?", (pool_id,))
            cursor.execute("DELETE FROM daily_supply_claims WHERE gacha_pool_id = ?", (pool_id,))
            cursor.execute("DELETE FROM gacha_pools WHERE gacha_pool_id = ?", (pool_id,))
    cursor.execute("DELETE FROM gacha_pool_items WHERE item_type = 'premium_currency'")
    cursor.execute(
        "UPDATE shop_items SET is_active = 0 WHERE item_id IN "
        "(SELECT item_id FROM shop_item_costs WHERE cost_type = 'premium')"
    )
    cursor.execute("DELETE FROM shop_item_costs WHERE cost_type = 'premium'")

    for table in ("user_titles", "titles", "user_achievement_progress", "fishing_records", "gacha_records"):
        cursor.execute(f"DROP TABLE IF EXISTS {table}")
    for table, column in (
        ("users", "premium_currency"), ("users", "current_title_id"),
        ("aquarium_upgrades", "cost_premium"), ("gacha_pools", "cost_premium_currency"),
    ):
        _drop_column(cursor, table, column)

    cursor.execute("INSERT OR REPLACE INTO db_meta (key, value) VALUES ('schema', ?)", (SCHEMA_MARK,))


def _upgrade_old_schema(db_path: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        empty, marker = _schema_marker(conn)
    if empty or marker != SCHEMA_MARK_1_0_0:
        return
    backup_path = _backup_database(db_path, "1.0.0")
    with closing(sqlite3.connect(db_path)) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            _upgrade_from_1_0_0(cursor)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    logger.warning(f"已把 1.0.0 的钓鱼数据库升级到新结构，升级前的数据库备份在 {backup_path}")


def run_migrations(db_path: str, migrations_dir: str):
    """
    运行所有待处理的数据库迁移脚本。
    """
    _upgrade_old_schema(db_path)
    # 确保版本表存在
    with sqlite3.connect(db_path) as conn:
        _check_schema(conn)
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL PRIMARY KEY)")
        cursor.execute("SELECT COUNT(*) FROM schema_version")
        if cursor.fetchone()[0] == 0:
            cursor.execute("INSERT INTO schema_version (version) VALUES (0)")
            logger.info("schema_version 表已初始化。")
        conn.commit()

    with sqlite3.connect(db_path) as conn:
        cursor = conn.cursor()
        current_version = get_current_version(cursor)
        logger.info(f"当前数据库版本: {current_version}")

    try:
        migration_files = sorted(
            [f for f in os.listdir(migrations_dir) if f.endswith(".py") and re.match(r"^\d{3}_", f)],
            key=lambda f: int(f.split("_")[0])
        )
    except FileNotFoundError:
        logger.warning(f"迁移目录 '{migrations_dir}' 不存在，跳过迁移。")
        return

    for filename in migration_files:
        version = int(filename.split("_")[0])
        if version > current_version:
            logger.info(f"正在应用迁移脚本: {filename}...")
            module_name = f"fishing_migration_{version}_{filename[:-3]}"
            migration_path = os.path.join(migrations_dir, filename)
            try:
                spec = importlib.util.spec_from_file_location(module_name, migration_path)
                if spec is None or spec.loader is None:
                    raise ImportError(f"无法从路径加载迁移脚本: {migration_path}")
                migration_module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(migration_module)

                with sqlite3.connect(db_path) as conn:
                    conn.row_factory = sqlite3.Row
                    cursor = conn.cursor()

                    try:
                        cursor.execute("BEGIN TRANSACTION")
                        migration_module.up(cursor)
                        # 在同一个事务中更新版本号
                        set_version(cursor, version)
                        conn.commit()
                        logger.info(f"成功应用迁移: {filename}")
                    except Exception as e:
                        conn.rollback()
                        logger.error(f"应用迁移失败: {filename}。错误: {e}")
                        raise
            except Exception as e:
                logger.error(f"加载迁移脚本失败: {migration_path}。错误: {e}")
                raise
