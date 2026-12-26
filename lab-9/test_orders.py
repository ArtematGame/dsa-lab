import json
import time
import sys
import urllib.request as web
from urllib.error import HTTPError
from uuid import UUID


def call(path, code=200, data=None):
    # Отправляем запрос к локальному сервису
    req = web.Request("http://127.0.0.1:8000"+path,
                      data=json.dumps(data).encode() if data else None,
                      headers={"Content-Type": "application/json"},
                      method="POST" if path.startswith("/orders") else "GET")
    try:
        res = web.urlopen(req, timeout=5)
    except HTTPError as exc:
        res = exc
    with res:
        body = res.read().decode()
        # Сверяем код ответа с ожидаемым
        assert res.status == code, body
        if path == "/metrics":
            return body
        print(res.status, path, body if code < 400 else str(data or ""), flush=True)
        return json.loads(body)


def batch():
    assert call("/health") == {"status": "ok"}
    ids = []
    for drink, qty, price in [("espresso", 1, 150), ("tea", 10, 120),
                              ("cappuccino", 2, 220), ("tea", 1, 120), ("espresso", 3, 150)]:
        item = call("/orders", 201, dict(drink=drink, quantity=qty))
        ids.append(str(UUID(item["id"])))
        assert item["total"] == qty*price and item["status"] == "in_progress"
    for oid in ids[:3]:
        assert call(f"/orders/{oid}/complete")["status"] == "completed"
    call(f"/orders/{ids[0]}/complete", 409)
    call("/orders/missing/complete", 404)
    for drink, qty in [("tea", 0), ("tea", 11), ("milk", 1)]:
        call("/orders", 422, dict(drink=drink, quantity=qty))
    metrics = call("/metrics")
    assert ids[0] not in metrics and '/orders/{order_id}/complete' in metrics
    assert 'path="/health"' not in metrics and 'path="/metrics"' not in metrics


if __name__ == "__main__":
    for i in range(int(sys.argv[1]) if len(sys.argv)>1 else 2):
        if i:
            time.sleep(10)
        batch()