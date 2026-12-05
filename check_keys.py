"""
Показывает, сколько ключей свободно и кому из покупателей не хватает своего ключа.
Ничего в базе не меняет. Запускать рядом с shop.db:  python check_keys.py
"""
import os
import sqlite3

path = os.path.join(os.environ.get("DATA_DIR", "data"), "shop.db")
db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)

print("Ключи по статусам:")
for status, n in db.execute("SELECT status, COUNT(*) FROM keys GROUP BY status"):
    print(f"  {status}: {n}")

rows = db.execute("""
    SELECT p.user_id, u.username, p.bought,
           (SELECT COUNT(*) FROM keys k WHERE k.user_id = p.user_id) AS got
    FROM (SELECT user_id, COUNT(*) AS bought FROM purchases GROUP BY user_id) p
    LEFT JOIN users u ON u.user_id = p.user_id
""").fetchall()

problem = [r for r in rows if r[3] < r[2]]
print(f"\nПокупателей, у которых ключей меньше, чем покупок: {len(problem)}")
for user_id, username, bought, got in problem:
    print(f"  id={user_id} @{username or '-'}: покупок {bought}, ключей {got}")
db.close()
