"""无消耗拟饵改为真的不消耗并调高售价；修正新手港湾的描述；记录自动钓鱼的提醒会话。

只改仍是上一版默认值的数据，管理员改过的保持不变。新库的鱼饵由 DataSetupService 按新售价写入。
"""

import sqlite3

# (名称, 原售价, 新售价)。拟饵挂上后一直生效：亮片拟饵每竿约多赚 4～8 金币，大师拟饵在传说之海每竿约多赚 70 金币
LURE_PRICES = [("亮片拟饵", 50, 2000), ("大师拟饵", 1000, 50000)]

ZONE1_NAME = "区域一：新手港湾"
ZONE1_OLD_DESC = "只能钓到0-4星鱼，4星鱼概率很低。"
ZONE1_NEW_DESC = "以1～2星鱼为主，偶尔能钓到3星鱼，4星鱼概率很低。"


def up(cursor: sqlite3.Cursor):
    for name, old_price, new_price in LURE_PRICES:
        row = cursor.execute(
            "SELECT bait_id FROM baits WHERE name = ? AND is_consumable = 0", (name,)
        ).fetchone()
        if not row:
            continue
        bait_id = row[0]
        cursor.execute("UPDATE baits SET cost = ? WHERE bait_id = ? AND cost = ?", (new_price, bait_id, old_price))
        # 商店里只卖这一种拟饵、只收金币的商品，按原价改成新价
        cursor.execute(
            """
            UPDATE shop_item_costs SET cost_amount = ?
            WHERE cost_type = 'coins' AND cost_amount = ? AND item_id IN (
                SELECT r.item_id FROM shop_item_rewards r
                WHERE r.reward_type = 'bait' AND r.reward_item_id = ? AND r.reward_quantity = 1
                  AND (SELECT COUNT(*) FROM shop_item_rewards r2 WHERE r2.item_id = r.item_id) = 1
            ) AND (SELECT COUNT(*) FROM shop_item_costs c2 WHERE c2.item_id = shop_item_costs.item_id) = 1
            """,
            (new_price, old_price, bait_id),
        )

    cursor.execute(
        "UPDATE fishing_zones SET description = ? WHERE id = 1 AND name = ? AND description = ?",
        (ZONE1_NEW_DESC, ZONE1_NAME, ZONE1_OLD_DESC),
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS user_notify_targets (
            user_id TEXT PRIMARY KEY,
            unified_msg_origin TEXT NOT NULL,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
        )
        """
    )
