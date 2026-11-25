"""Измерение по журналу SQLAlchemy. Запуск с Mac из папки ЛР6 до остальных проверок."""
# Измерение задачи 4: сравниваем число SQL-запросов для
# одинакового GraphQL-запроса с DataLoader и без него.
import csv
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
import urllib.request

# Точно запрос А из методички: вложенные ресторан, позиции и блюда.
QUERY = '''query A($status: OrderStatus) {
  orders(status: $status) {
    id status total customerName
    restaurant { name }
    items { quantity price dish { name } }
  }
}'''
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "results"
OUT.mkdir(exist_ok=True)


def compose(*args, env=None):
    return subprocess.run(["docker", "compose", *args], cwd=ROOT, env=env, text=True, capture_output=True, check=True).stdout


rows = {}
try:
    # Перезапускаем API, чтобы переключить режим загрузчиков.
    for mode in ["false", "true"]:
        compose("up", "-d", "--wait", "--force-recreate", "api", env={**os.environ, "USE_DATALOADERS": mode})
        # Таблица 6: два статуса и вариант без фильтра.
        for status in ["CANCELLED", "READY", "ALL"]:
            since = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            body = {"query": QUERY, "variables": {} if status == "ALL" else {"status": status}}
            request = urllib.request.Request("http://localhost:8000/graphql", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=60) as response:
                data = json.load(response)
            assert not data.get("errors"), data
            log = compose("logs", "--no-color", "--no-log-prefix", "--since", since, "api")
            # Считаем именно SQL-команды в журнале SQLAlchemy,
            # а не число строк ответа GraphQL.
            count = len(re.findall(r"INFO sqlalchemy\.engine\.Engine (?:SELECT|INSERT|UPDATE|DELETE)\b", log))
            prefix = f"{status}_{'loaders' if mode == 'true' else 'plain'}"
            (OUT / f"{prefix}.log").write_text(log)
            (OUT / f"{prefix}.json").write_text(json.dumps({**body, "response": data}, ensure_ascii=False, indent=2))
            orders = data["data"]["orders"]
            row = rows.setdefault(status, {"status": status, "orders": len(orders)})
            assert row["orders"] == len(orders)
            row["with_loaders" if mode == "true" else "without_loaders"] = count
            # С загрузчиками: 1 запрос заказов + 3 пакетных чтения.
            # Без них: чтение связей для каждой строки отдельно (N+1).
            expected = 4 if mode == "true" else 1 + 2 * len(orders) + sum(len(o["items"]) for o in orders)
            assert count == expected, (prefix, count, expected)
            print(prefix, "orders=", len(orders), "SQL=", count, flush=True)
# Возвращаем обычный режим DataLoader даже при сбое измерений.
finally:
    compose("up", "-d", "--wait", "api", env={**os.environ, "USE_DATALOADERS": "true"})
with (OUT / "sql_counts.csv").open("w") as f:
    writer = csv.DictWriter(f, fieldnames=["status", "orders", "without_loaders", "with_loaders"])
    writer.writeheader()
    writer.writerows(rows.values())
(OUT / "sql_counts.json").write_text(json.dumps(list(rows.values()), indent=2))
print("PASS: число запросов с DataLoader одинаково при 20 и 100 заказах.")
