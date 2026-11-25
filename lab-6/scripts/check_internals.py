# ========================================================================
# ВНУТРЕННИЕ ПРОВЕРКИ.
# Контролируют очереди подписчиков, порядок DataLoader, независимость
# контекста, маскировку ошибок и неизменность цены в оформленном заказе.
# ========================================================================

"""Проверка очередей, порядка пакетных результатов, фиксации цены и маскировки ошибок."""
# Импортируем нужные классы, функции или модули; зависимости перечислены в requirements.
import asyncio
# Импортируем нужные классы, функции или модули; зависимости перечислены в requirements.
from decimal import Decimal
# Импортируем нужные классы, функции или модули; зависимости перечислены в requirements.
from unittest.mock import AsyncMock, patch
# Импортируем нужные классы, функции или модули; зависимости перечислены в requirements.
from sqlalchemy import select
# Импортируем нужные классы, функции или модули; зависимости перечислены в requirements.
from app import db, events, services
# Импортируем нужные классы, функции или модули; зависимости перечислены в requirements.
from app.schema import get_context, load_dishes, load_items, load_restaurants, schema

# Функция main; параметры заданы в её сигнатуре.
async def main():
    one, two = events.subscribe(777777), events.subscribe(777777)
    event = events.OrderStatusChanged(777777, db.OrderStatus.ACCEPTED)
    events.publish(event)
    # Проверяем инвариант; при неверном условии возникает AssertionError.
    assert await one.get() == event == await two.get()
    events.unsubscribe(777777, one)
    events.unsubscribe(777777, two)
    # Проверяем инвариант; при неверном условии возникает AssertionError.
    assert 777777 not in events._queues
    # Проверяем инвариант; при неверном условии возникает AssertionError.
    assert [r.id if r else None for r in await load_restaurants([3, 1, 999999])] == [3, 1, None]
    # Проверяем инвариант; при неверном условии возникает AssertionError.
    assert [r.id if r else None for r in await load_dishes([10, 1, 999999])] == [10, 1, None]
    # Проверяем инвариант; при неверном условии возникает AssertionError.
    assert await load_items([999999]) == [[]]
    contexts = await get_context(), await get_context()
    # Проверяем инвариант; при неверном условии возникает AssertionError.
    assert contexts[0]["dishes"] is not contexts[1]["dishes"]
    # Открываем контекстный менеджер, гарантирующий закрытие ресурса.
    with patch("app.db.list_orders", new=AsyncMock(side_effect=RuntimeError("SECRET SQL"))):
        result = await schema.execute("{ orders { id } }", context_value=await get_context())
        # Проверяем инвариант; при неверном условии возникает AssertionError.
        assert result.errors[0].message == "Internal error"
        # Проверяем инвариант; при неверном условии возникает AssertionError.
        assert result.errors[0].extensions["code"] == "INTERNAL_ERROR"
        # Проверяем инвариант; при неверном условии возникает AssertionError.
        assert "SECRET" not in str(result.errors[0].formatted)
    # Позиция хранит цену на момент оформления, даже после изменения меню.
    order = await services.create_order(1, "Проверка цены", "Учебный адрес", [(1, 20)])
    old = (await db.get_dish(1)).price
    # Начинаем участок, где ошибки будут обработаны блоками except/finally.
    try:
        # Открываем асинхронный контекст: ресурс закрывается автоматически.
        async with db.Session() as session, session.begin():
            dish = await session.get(db.DishRow, 1)
            dish.price = old + Decimal("100.00")
        item = (await db.get_items(order.id))[0]
        # Проверяем инвариант; при неверном условии возникает AssertionError.
        assert item.price == old
        # Проверяем инвариант; при неверном условии возникает AssertionError.
        assert (await db.get_order(order.id)).total == old * 20
    # Эта секция выполнится даже при ошибке и освободит ресурсы.
    finally:
        # Открываем асинхронный контекст: ресурс закрывается автоматически.
        async with db.Session() as session, session.begin():
            dish = await session.get(db.DishRow, 1)
            dish.price = old
    # Отключение подписки освобождает очередь через finally.
    iterator = await schema.subscribe(f'subscription {{ orderStatusChanged(orderId: "{order.id}") {{ status }} }}', context_value=await get_context())
    # Дожидаемся результата асинхронной операции, не блокируя другие задачи.
    await anext(iterator)
    # Проверяем инвариант; при неверном условии возникает AssertionError.
    assert order.id in events._queues
    # Дожидаемся результата асинхронной операции, не блокируя другие задачи.
    await iterator.aclose()
    # Проверяем инвариант; при неверном условии возникает AssertionError.
    assert order.id not in events._queues
    print("PASS: две очереди, отписка, порядок и отсутствующие ключи, отдельный контекст, INTERNAL_ERROR, фиксация цены, очистка подписки.")
    # Дожидаемся результата асинхронной операции, не блокируя другие задачи.
    await db.engine.dispose()

# Запускает код только при прямом запуске файла, не при импорте.
if __name__ == "__main__":
    asyncio.run(main())
