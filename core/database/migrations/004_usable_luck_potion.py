"""幸运药水改为可以使用。

原来标成不可使用，每日补给池发给玩家后「使用」只会提示无法使用。只改仍是原设置的内置道具。
"""

import sqlite3


def up(cursor: sqlite3.Cursor):
    cursor.execute(
        "UPDATE items SET is_consumable = 1 "
        "WHERE name = '幸运药水' AND effect_type = 'RARE_FISH_BOOST' AND is_consumable = 0"
    )
