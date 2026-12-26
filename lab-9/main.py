import asyncio
import json
import logging
import sys
import time
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Response
from prometheus_client import Counter, Gauge, Histogram, generate_latest, CONTENT_TYPE_LATEST
from pydantic import BaseModel, Field

app = FastAPI(title="Кофейня")
# Задаём цены за одну порцию в рублях
prices = {"espresso": 150, "cappuccino": 220, "tea": 120}
orders = {}
log = logging.getLogger("orders")
log.setLevel(logging.INFO)
log.propagate = False
log.addHandler(logging.StreamHandler(sys.stdout))

# Считаем ответы по методу, маршруту и коду HTTP
requests = Counter("http_requests_total", "HTTP responses", ["method", "path", "status"])
duration = Histogram("http_request_duration_seconds", "Response time", ["method", "path"],
                     buckets=(.005, .01, .05, .1, .2, .21, .22, .25, .5, 1, 2, 5))
# Разделяем заказы по напиткам и отслеживаем очередь
created = Counter("orders_created_total", "Paid orders", ["drink"])
active = Gauge("orders_in_progress", "Orders being prepared")


class Order(BaseModel):
    drink: Literal["espresso", "cappuccino", "tea"]
    quantity: int = Field(strict=True, ge=1, le=10)


def event(name, oid):
    # Связываем события одного заказа по его идентификатору
    log.info(json.dumps(dict(timestamp=datetime.now(timezone.utc).isoformat(),
                             level="INFO", event=name, order_id=oid)))


@app.middleware("http")
async def measure(request, call_next):
    # Исключаем служебные проверки из статистики
    if request.url.path in ("/health", "/metrics"):
        return await call_next(request)
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        # Используем шаблон пути, чтобы не создавать ряд для каждого заказа
        path = getattr(request.scope.get("route"), "path", "unmatched")
        requests.labels(request.method, path, str(status)).inc()
        duration.labels(request.method, path).observe(time.perf_counter() - start)


@app.post("/orders", status_code=201)
async def create(data: Order):
    # Создаём идентификатор до оплаты
    oid = str(uuid4())
    # Имитируем успешную оплату за 200 мс
    await asyncio.sleep(.2)
    orders[oid] = dict(id=oid, **data.model_dump(), total=prices[data.drink]*data.quantity,
                       status="in_progress")
    # Учитываем оплаченный заказ в очереди
    created.labels(data.drink).inc()
    active.inc()
    event("order_created", oid)
    return orders[oid]


@app.post("/orders/{order_id}/complete")
async def complete(order_id: str):
    # Проверяем наличие заказа и исключаем повторное завершение
    item = orders.get(order_id)
    if not item:
        raise HTTPException(404, "Order not found")
    if item["status"] == "completed":
        raise HTTPException(409, "Already completed")
    item["status"] = "completed"
    # Уменьшаем очередь только при первом завершении
    active.dec()
    event("order_completed", order_id)
    return item


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})