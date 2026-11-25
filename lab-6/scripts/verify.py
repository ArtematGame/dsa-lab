"""Проверки через реальные HTTP и WebSocket. Запускать после замеров на seed-данных."""
# Проверки раздела VII: бизнес-цепочка, ошибки мутаций
# и работа GraphQL-подписки на изменение заказа.
import asyncio
import json
from decimal import Decimal
from pathlib import Path
import httpx
from websockets.asyncio.client import connect

HTTP = "http://localhost:8000/graphql"
WS = "ws://localhost:8000/graphql"
records = []


async def execute(client, label, query, variables=None, code=None):
    body = {"query": query, "variables": variables or {}}
    response = await client.post(HTTP, json=body)
    response.raise_for_status()
    result = response.json()
    records.append({"name": label, **body, "response": result})
    if code:
        assert result["errors"][0]["extensions"]["code"] == code, result
        assert all(v is None for v in result["data"].values()), result
    else:
        assert not result.get("errors"), result
    return result.get("data")


async def create(client, label="Создание заказа", items=None, restaurant="1"):
    data = await execute(client, label, '''mutation Create($input: CreateOrderInput!) {
      createOrder(input: $input) { id status total items { quantity price amount } }
    }''', {"input": {"restaurantId": restaurant, "customerName": "Даниил Волков", "deliveryAddress": "Новосибирск, ул. Кирова, 10", "items": items or [{"dishId": "1", "quantity": 2}, {"dishId": "2", "quantity": 1}]}})
    order = data["createOrder"]
    assert order["status"] == "CREATED"
    assert Decimal(order["total"]) == sum(Decimal(i["amount"]) for i in order["items"])
    return order["id"]


async def transition(client, field, oid, code=None, extra=""):
    return await execute(client, field, f'mutation {{ {field}(id: "{oid}"{extra}) {{ id status cancelReason }} }}', code=code)


async def start(ws, oid):
    await ws.send(json.dumps({"type": "connection_init"}))
    assert json.loads(await asyncio.wait_for(ws.recv(), 5))["type"] == "connection_ack"
    query = f'subscription {{ orderStatusChanged(orderId: "{oid}") {{ id status cancelReason }} }}'
    await ws.send(json.dumps({"id": "1", "type": "subscribe", "payload": {"query": query}}))
    return query


async def recv(ws):
    return json.loads(await asyncio.wait_for(ws.recv(), 5))


async def lifecycle(client, cancelled=False):
    oid = await create(client, "Заказ для подписки")
    async with connect(WS, subprotocols=["graphql-transport-ws"]) as ws:
        query = await start(ws, oid)
        messages = [await recv(ws)]
        await transition(client, "acceptOrder", oid)
        if cancelled:
            await transition(client, "cancelOrder", oid, extra=', reason: "Изменились планы"')
        else:
            await transition(client, "markOrderReady", oid)
            await transition(client, "markOrderDelivered", oid)
        # Читаем после всех мутаций: проверяем сохранение промежуточных состояний.
        while True:
            msg = await recv(ws)
            messages.append(msg)
            if msg["type"] == "complete":
                break
        states = [m["payload"]["data"]["orderStatusChanged"]["status"] for m in messages if m["type"] == "next"]
        expected = ["CREATED", "ACCEPTED", "CANCELLED"] if cancelled else ["CREATED", "ACCEPTED", "READY", "DELIVERED"]
        assert states == expected, states
        records.append({"name": "Подписка с отменой" if cancelled else "Подписка основного пути", "query": query, "messages": messages})
    async with connect(WS, subprotocols=["graphql-transport-ws"]) as ws:
        query = await start(ws, oid)
        first, last = await recv(ws), await recv(ws)
        assert first["payload"]["data"]["orderStatusChanged"]["status"] == expected[-1]
        assert last["type"] == "complete"
        records.append({"name": "Подписка на конечное состояние", "query": query, "messages": [first, last]})
    return oid


async def main():
    async with httpx.AsyncClient(timeout=30) as client:
        restaurants = await execute(client, "Рестораны и меню", "{ restaurants { id name address dishes { id name price restaurant { id } } } }")
        assert len(restaurants["restaurants"]) == 5
        assert all(len(r["dishes"]) == 10 for r in restaurants["restaurants"])
        await execute(client, "Заказ со всеми связанными данными", '''{ order(id: "1") {
          id status total createdAt customerName deliveryAddress cancelReason
          restaurant { id name address dishes { id name price } }
          items { quantity price amount dish { id name price restaurant { id name } } }
        } }''')
        accepted = await execute(client, "Принятые заказы", "{ orders(status: ACCEPTED) { id status } }")
        assert len(accepted["orders"]) >= 20
        assert all(o["status"] == "ACCEPTED" for o in accepted["orders"])
        missing = await execute(client, "Поиск отсутствующего заказа", '{ order(id: "999999") { id } }')
        assert missing["order"] is None
        for label, items in [
            ("Блюдо другого ресторана", [{"dishId": "11", "quantity": 1}]),
            ("Пустой заказ", []),
            ("Повтор блюда", [{"dishId": "1", "quantity": 1}, {"dishId": "1", "quantity": 2}]),
            ("Ноль порций", [{"dishId": "1", "quantity": 0}]),
            ("Больше 20 порций", [{"dishId": "1", "quantity": 21}]),
            ("Больше 10 позиций", [{"dishId": str(i), "quantity": 1} for i in range(1, 12)]),
        ]:
            await execute(client, label, '''mutation($input: CreateOrderInput!) {
              createOrder(input: $input) { id }
            }''', {"input": {"restaurantId": "1", "customerName": "Даниил", "deliveryAddress": "Новосибирск", "items": items}}, code="VALIDATION_ERROR")
        await transition(client, "acceptOrder", "5", code="TRANSITION_NOT_ALLOWED")
        same = await execute(client, "После недопустимого перехода", '{ order(id: "5") { id status } }')
        assert same["order"]["status"] == "CANCELLED"
        await transition(client, "acceptOrder", "999999", code="NOT_FOUND")
        await transition(client, "acceptOrder", "abc", code="VALIDATION_ERROR")
        for cancelled in [False, True]:
            await lifecycle(client, cancelled)
        oid = await create(client, "Проверка отмены")
        for reason in ['аб', 'я' * 201]:
            await transition(client, "cancelOrder", oid, code="VALIDATION_ERROR", extra=", reason: " + json.dumps(reason))
        await transition(client, "cancelOrder", oid, extra=', reason: "Отмена клиентом"')
        oid = await create(client, "Отмена готового заказа")
        await transition(client, "acceptOrder", oid)
        await transition(client, "markOrderReady", oid)
        await transition(client, "cancelOrder", oid, code="TRANSITION_NOT_ALLOWED", extra=', reason: "Отмена клиентом"')
        # Конкурирующие переходы: блокировка строки допускает только один accept.
        oid = await create(client, "Конкурентное принятие")
        query = f'mutation {{ acceptOrder(id: "{oid}") {{ id status }} }}'
        results = await asyncio.gather(*[client.post(HTTP, json={"query": query}) for _ in range(2)])
        bodies = [r.json() for r in results]
        assert sum("errors" not in r for r in bodies) == 1, bodies
        assert next(r for r in bodies if "errors" in r)["errors"][0]["extensions"]["code"] == "TRANSITION_NOT_ALLOWED"
        records.append({"name": "Конкурентное принятие", "query": query, "responses": bodies})
        async with connect(WS, subprotocols=["graphql-transport-ws"]) as ws:
            query = await start(ws, "999999")
            messages = [await recv(ws)]
            assert messages[0]["payload"]["errors"][0]["extensions"]["code"] == "NOT_FOUND", messages
            records.append({"name": "Подписка отсутствующего заказа", "query": query, "messages": messages})
    target = Path("results/verification.json")
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(records, ensure_ascii=False, indent=2))
    print(f"PASS: {len(records)} проверок. Полные запросы и ответы: {target}")


if __name__ == "__main__":
    asyncio.run(main())
