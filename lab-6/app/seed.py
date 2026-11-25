# Генератор тестовых данных для проверки запросов, мутаций и числа SQL-запросов: задача 2.3 методички
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from sqlalchemy import func, select
from app import db


# Запуск через python -m app.seed после старта PostgreSQL.
async def main():
    await db.create_tables()
    async with db.Session() as session, session.begin():
        # Не дублируем тестовые записи при повторном запуске seed.
        if await session.scalar(select(func.count()).select_from(db.RestaurantRow)):
            print("База уже заполнена. Данные сохранены.")
            return
        names = ["Сибирская кухня", "Пицца у дома", "Лапша и рис", "Зелёная тарелка", "Гриль на Ленина"]
        # Создаём ровно пять ресторанов для учебного сценария.
        for i, name in enumerate(names, 1):
            session.add(db.RestaurantRow(id=i, name=name, address=f"Новосибирск, ул. Ленина, {i * 5}"))
        await session.flush()
        dishes = {}
        # По десять блюд в каждом ресторане = 50 блюд всего.
        for rid in range(1, 6):
            for j in range(1, 11):
                did = (rid - 1) * 10 + j
                dishes[did] = db.DishRow(id=did, restaurant_id=rid, name=f"Блюдо {rid}.{j}", price=Decimal(150 + rid * 20 + j * 15) + Decimal("0.50"))
                session.add(dishes[did])
        await session.flush()
        statuses = list(db.OrderStatus)
        started = datetime(2026, 11, 14, 6, 0, tzinfo=timezone.utc)
        # Создаём 100 заказов, распределяя по 20 на каждый статус;
        # разное количество позиций нужно для эксперимента N+1.
        for n in range(100):
            rid = (n // 5) % 5 + 1
            status = statuses[n % 5]
            items = [((rid - 1) * 10 + j + 1, j + 1) for j in range(n % 4 + 1)]
            # Итог заказа равен сумме цена * количество по позициям.
            total = sum((dishes[d].price * q for d, q in items), Decimal("0.00"))
            order = db.OrderRow(restaurant_id=rid, customer_name=f"Клиент {n + 1}", delivery_address=f"Новосибирск, ул. Кирова, {n + 1}", status=status,
                                cancel_reason="Изменились планы" if status == db.OrderStatus.CANCELLED else None,
                                total=total, created_at=started + timedelta(minutes=n))
            session.add(order)
            await session.flush()
            session.add_all([db.OrderItemRow(order_id=order.id, dish_id=d, quantity=q, price=dishes[d].price) for d, q in items])
    print("Создано: 5 ресторанов, 50 блюд, 100 заказов (по 20 в каждом состоянии).")
    # Закрываем соединения после отдельного запуска seed-команды.
    await db.engine.dispose()


# Асинхронную функцию запускает event loop библиотеки asyncio.
if __name__ == "__main__":
    asyncio.run(main())
