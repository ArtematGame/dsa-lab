# Слой services реализует правила доставки из раздела I методички.
# Он ничего не знает о Strawberry: GraphQL лишь вызывает эти операции.
from decimal import Decimal
from sqlalchemy import select
from app import db, events


# Сущность (ресторан, блюдо, заказ) отсутствует в базе.
class NotFound(Exception):
    pass


# Попытка изменить состояние вопреки таблице 3 методички.
class TransitionNotAllowed(Exception):
    pass


# Нарушение ограничений состава заказа или причины отмены.
class OrderValidationError(Exception):
    pass


# Оформление заказа: валидируем состав, принадлежность блюд
# ресторану, считаем итог и сохраняем заказ вместе с позициями.
async def create_order(restaurant_id: int, customer_name: str, delivery_address: str, items: list[tuple[int, int]]):
    # По условию в заказе от 1 до 10 разных позиций.
    if not 1 <= len(items) <= 10:
        raise OrderValidationError("В заказе должно быть от 1 до 10 позиций")
    # Множество удаляет дубликаты: повтор блюда означал бы две позиции.
    if len({dish_id for dish_id, _ in items}) != len(items):
        raise OrderValidationError("Блюдо может входить в заказ только одной позицией")
    # Каждая позиция содержит от 1 до 20 порций.
    if any(not 1 <= quantity <= 20 for _, quantity in items):
        raise OrderValidationError("Количество порций должно быть от 1 до 20")
    # Удаляем краевые пробелы до проверки обязательных полей.
    customer_name, delivery_address = customer_name.strip(), delivery_address.strip()
    if not customer_name or len(customer_name) > 200:
        raise OrderValidationError("Имя клиента должно содержать от 1 до 200 символов")
    if not delivery_address or len(delivery_address) > 300:
        raise OrderValidationError("Адрес доставки должен содержать от 1 до 300 символов")
    # Одна транзакция: либо заказ и все позиции сохранятся вместе,
    # либо при ошибке не сохранится ничего.
    async with db.Session() as session, session.begin():
        if await session.get(db.RestaurantRow, restaurant_id) is None:
            raise NotFound(f"Ресторан {restaurant_id} не найден")

        # Одним SELECT получаем блюда; блокировка FOR UPDATE защищает
        # прочитанные цены от конкурентного обновления до commit.
        dishes = {r.id: r for r in (await session.scalars(
            select(db.DishRow).where(db.DishRow.id.in_([i for i, _ in items])).with_for_update()
        )).all()}
        for dish_id, _ in items:
            if dish_id not in dishes:
                raise NotFound(f"Блюдо {dish_id} не найдено")
            if dishes[dish_id].restaurant_id != restaurant_id:
                raise OrderValidationError(f"Блюдо {dish_id} не принадлежит ресторану {restaurant_id}")
        # Денежная сумма считается в Decimal, не float, чтобы избежать
        # ошибок двоичного округления стоимости заказа.
        total = sum((dishes[i].price * q for i, q in items), Decimal("0.00"))
        if total > Decimal("99999999.99"):
            raise OrderValidationError("Сумма заказа превышает допустимое значение")
        order = db.OrderRow(restaurant_id=restaurant_id, customer_name=customer_name,
                            delivery_address=delivery_address, status=db.OrderStatus.CREATED, total=total)
        # flush отправляет INSERT и выдаёт order.id до фиксации транзакции.
        session.add(order)
        await session.flush()
        session.add_all([db.OrderItemRow(order_id=order.id, dish_id=i, quantity=q, price=dishes[i].price) for i, q in items])
    # Событие публикуется после выхода из транзакции (после commit),
    # поэтому подписчик читает уже сохранённое состояние CREATED.
    events.publish(events.OrderStatusChanged(order.id, order.status))
    return order


# Единый механизм смены статуса для всех бизнес-событий.
# allowed задаёт разрешённые исходные состояния, target — целевое.
async def _transition(order_id: int, event: str, allowed: set[db.OrderStatus], target: db.OrderStatus, reason=None):
    async with db.Session() as session, session.begin():
        # FOR UPDATE блокирует строку заказа: две параллельные мутации
        # не должны пройти проверку одного старого статуса одновременно.
        order = await session.scalar(select(db.OrderRow).where(db.OrderRow.id == order_id).with_for_update())
        if order is None:
            raise NotFound(f"Заказ {order_id} не найден")
        # Проверяем таблицу переходов: доставленный/отменённый заказ
        # нельзя повторно принять, подготовить или отменить.
        if order.status not in allowed:
            raise TransitionNotAllowed(f"Событие {event} недопустимо в состоянии {order.status.value}")
        # Отмена разрешена лишь до READY; причина обязательна
        # и после удаления пробелов содержит от 3 до 200 символов.
        if event == "cancel":
            reason = reason.strip()
            if not 3 <= len(reason) <= 200:
                raise OrderValidationError("Причина отмены должна содержать от 3 до 200 символов")
            order.cancel_reason = reason
        order.status = target

    # Уведомляем WebSocket-подписчиков только после сохранения статуса.
    events.publish(events.OrderStatusChanged(order.id, target))
    return order


# CREATED -> ACCEPTED: ресторан принял заказ.
async def accept(order_id: int):
    return await _transition(order_id, "accept", {db.OrderStatus.CREATED}, db.OrderStatus.ACCEPTED)


# ACCEPTED -> READY: ресторан закончил приготовление.
async def mark_ready(order_id: int):
    return await _transition(order_id, "mark_ready", {db.OrderStatus.ACCEPTED}, db.OrderStatus.READY)


# READY -> DELIVERED: заказ передан клиенту (конечный статус).
async def mark_delivered(order_id: int):
    return await _transition(order_id, "mark_delivered", {db.OrderStatus.READY}, db.OrderStatus.DELIVERED)


# CREATED/ACCEPTED -> CANCELLED: клиент отказался до готовности.
async def cancel(order_id: int, reason: str):
    return await _transition(order_id, "cancel", {db.OrderStatus.CREATED, db.OrderStatus.ACCEPTED}, db.OrderStatus.CANCELLED, reason)
