# Слой GraphQL описывает публичный контракт клиента с сервисом
import logging
import os
from datetime import datetime
from decimal import Decimal
from typing import AsyncGenerator

import strawberry
from graphql import GraphQLError
from strawberry.dataloader import DataLoader
from strawberry.types import Info
from app import db, events, services

log = logging.getLogger(__name__)
# Публикуем те же пять статусов, что использует бизнес-логика
OrderStatus = strawberry.enum(db.OrderStatus)
# После доставки или отмены подписке больше нечего отслеживать
FINAL_STATES = {db.OrderStatus.DELIVERED, db.OrderStatus.CANCELLED}
# Исключения доменного слоя преобразуются в extensions.code стандартного ответа GraphQL по таблице 5 методички
ERROR_CODES = {
    services.NotFound: "NOT_FOUND",
    services.TransitionNotAllowed: "TRANSITION_NOT_ALLOWED",
    services.OrderValidationError: "VALIDATION_ERROR",
}


# GraphQL ID приходит как строка; БД ожидает положительный int
# Не допускаем нулевые/отрицательные ID и числа вне диапазона int4
def parse_id(value: strawberry.ID) -> int:
    try:
        result = int(value)
        if not 0 < result <= 2147483647:
            raise ValueError
        return result
    except (ValueError, TypeError):
        raise GraphQLError("Идентификатор должен быть положительным целым числом", extensions={"code": "VALIDATION_ERROR"})


# Единая граница обработки ошибок: доменные ошибки понятны клиенту, прочие скрываются под INTERNAL_ERROR и пишутся в лог
async def call(operation):
    try:
        return await operation
    except tuple(ERROR_CODES) as exc:
        raise GraphQLError(str(exc), extensions={"code": ERROR_CODES[type(exc)]}) from exc
    except Exception:
        log.exception("Ошибка выполнения операции")
        raise GraphQLError("Internal error", extensions={"code": "INTERNAL_ERROR"}) from None


# DataLoader передаёт набор ID в одну функцию db, а ответ должен иметь тот же порядок, что входные ключи (включая отсутствующие)
async def load_restaurants(ids):
    found = await db.get_restaurants(ids)
    return [found.get(i) for i in ids]


# Пакетно разрешаем связи OrderItem.dish, избегая N запросов
async def load_dishes(ids):
    found = await db.get_dishes(ids)
    return [found.get(i) for i in ids]


# За один SQL читаем позиции сразу нескольких заказов
async def load_items(ids):
    found = await db.get_items_by_orders(ids)
    return [found.get(i, []) for i in ids]


# Для каждого GraphQL-запроса создаются новые DataLoader
async def get_context() -> dict:
    return {
        "use_loaders": os.getenv("USE_DATALOADERS", "true").lower() == "true",
        "restaurants": DataLoader(load_fn=load_restaurants),
        "dishes": DataLoader(load_fn=load_dishes),
        "items": DataLoader(load_fn=load_items),
    }


# Strawberry превращает Python-класс в тип Restaurant схемы GraphQL
@strawberry.type
class Restaurant:
    id: strawberry.ID
    name: str
    address: str

    @strawberry.field
    # Вложенное меню ресторана загружается только при запросе поля dishes
    async def dishes(self) -> list["Dish"]:
        return [to_dish(r) for r in await call(db.list_dishes(int(self.id)))]


@strawberry.type
class Dish:
    id: strawberry.ID
    name: str
    price: Decimal
    restaurant_id: strawberry.Private[int]

    @strawberry.field
    # Через context выбираем пакетный или обычный поиск ресторана
    async def restaurant(self, info: Info) -> Restaurant:
        row = await call(info.context["restaurants"].load(self.restaurant_id) if info.context["use_loaders"] else db.get_restaurant(self.restaurant_id))
        return to_restaurant(row)


# Количество и цена хранятся отдельно, сумма позиции вычисляется
@strawberry.type
class OrderItem:
    dish_id: strawberry.Private[int]
    quantity: int
    price: Decimal

    @strawberry.field
    # amount = зафиксированная цена порции * количество порций
    def amount(self) -> Decimal:
        return self.price * self.quantity

    @strawberry.field
    # Данные блюда подтягиваются лишь если они нужны в GraphQL-запросе
    async def dish(self, info: Info) -> Dish:
        row = await call(info.context["dishes"].load(self.dish_id) if info.context["use_loaders"] else db.get_dish(self.dish_id))
        return to_dish(row)


@strawberry.type
class Order:
    id: strawberry.ID
    status: OrderStatus
    total: Decimal
    created_at: datetime
    customer_name: str
    delivery_address: str
    cancel_reason: str | None
    restaurant_id: strawberry.Private[int]

    @strawberry.field
    async def restaurant(self, info: Info) -> Restaurant:
        row = await call(info.context["restaurants"].load(self.restaurant_id) if info.context["use_loaders"] else db.get_restaurant(self.restaurant_id))
        return to_restaurant(row)

    @strawberry.field
    # Позиции заказа в режиме DataLoader запрашиваются пакетно сразу для всех заказов, возвращённых корневым запросом
    async def items(self, info: Info) -> list[OrderItem]:
        rows = await call(info.context["items"].load(int(self.id)) if info.context["use_loaders"] else db.get_items(int(self.id)))
        return [OrderItem(dish_id=r.dish_id, quantity=r.quantity, price=r.price) for r in rows]


# Преобразуем SQLAlchemy-модель в объект публичной GraphQL-схемы
def to_restaurant(row):
    return Restaurant(id=strawberry.ID(str(row.id)), name=row.name, address=row.address)


# Private restaurant_id нужен внутреннему resolver для связанного поля
def to_dish(row):
    return Dish(id=strawberry.ID(str(row.id)), name=row.name, price=row.price, restaurant_id=row.restaurant_id)


# Отделяем структуру хранилища (OrderRow) от контракта API (Order)
def to_order(row):
    return Order(id=strawberry.ID(str(row.id)), status=row.status, total=row.total, created_at=row.created_at,
                 customer_name=row.customer_name, delivery_address=row.delivery_address,
                 cancel_reason=row.cancel_reason, restaurant_id=row.restaurant_id)


# Клиент передаёт ID блюда и число порций, а не цену, она фиксируется сервером по базе в момент оформления заказа
@strawberry.input
class CreateOrderItemInput:
    dish_id: strawberry.ID
    quantity: int


# Входной объект мутации описывает ресторан, клиента и позиции
@strawberry.input
class CreateOrderInput:
    restaurant_id: strawberry.ID
    customer_name: str
    delivery_address: str
    items: list[CreateOrderItemInput]


# Query — чтение без изменения состояния: заказ, список заказов, список ресторанов; 
# вызываем только функции db
@strawberry.type
class Query:
    @strawberry.field
    async def order(self, id: strawberry.ID) -> Order | None:
        row = await call(db.get_order(parse_id(id)))
        return to_order(row) if row else None

    @strawberry.field
    async def orders(self, status: OrderStatus | None = None) -> list[Order]:
        return [to_order(r) for r in await call(db.list_orders(status))]

    @strawberry.field
    async def restaurants(self) -> list[Restaurant]:
        return [to_restaurant(r) for r in await call(db.list_restaurants())]


# Mutation — изменение бизнес-состояния; resolver не выполняет SQL и передаёт работу сервисному слою
@strawberry.type
class Mutation:
    @strawberry.mutation
    # Список объектов GraphQL превращаем в пары (dish_id, quantity), затем services проверяет все ограничения и создаёт заказ
    async def create_order(self, input: CreateOrderInput) -> Order | None:
        items = [(parse_id(i.dish_id), i.quantity) for i in input.items]
        return to_order(await call(services.create_order(parse_id(input.restaurant_id), input.customer_name, input.delivery_address, items)))

    @strawberry.mutation
    # Ресторан принимает только заказ CREATED
    async def accept_order(self, id: strawberry.ID) -> Order | None:
        return to_order(await call(services.accept(parse_id(id))))

    @strawberry.mutation
    # Смена ACCEPTED -> READY через правило services.mark_ready
    async def mark_order_ready(self, id: strawberry.ID) -> Order | None:
        return to_order(await call(services.mark_ready(parse_id(id))))

    @strawberry.mutation
    # Смена READY -> DELIVERED конечный статус заказа
    async def mark_order_delivered(self, id: strawberry.ID) -> Order | None:
        return to_order(await call(services.mark_delivered(parse_id(id))))

    @strawberry.mutation
    # Проверяем отмену в services причину клиент задаёт явно
    async def cancel_order(self, id: strawberry.ID, reason: str) -> Order | None:
        return to_order(await call(services.cancel(parse_id(id), reason)))


# Subscription — поток ответов через WebSocket, а не единичный HTTP-ответ: отправляем текущий заказ и каждое его изменение
@strawberry.type
class Subscription:
    @strawberry.subscription
    async def order_status_changed(self, order_id: strawberry.ID) -> AsyncGenerator[Order | None, None]:
        oid = parse_id(order_id)
        # Регистрируем очередь до чтения текущего заказа, чтобы не потерять изменение, произошедшее между чтением и ожиданием
        queue = events.subscribe(oid)
        try:
            row = await call(db.get_order(oid))
            if row is None:
                raise GraphQLError(f"Заказ {oid} не найден", extensions={"code": "NOT_FOUND"})
            # Сразу отправляем состояние заказа при подключении клиента
            yield to_order(row)
            status = row.status
            while status not in FINAL_STATES:
                # Ждём новое событие без блокирования других запросов API
                event = await queue.get()
                # После уведомления повторно читаем актуальные данные из БД
                row = await call(db.get_order(oid))
                order = to_order(row)
                status = event.status
                order.status = status

                if status != db.OrderStatus.CANCELLED:
                    order.cancel_reason = None
                yield order
        # finally выполнится и при штатном конце, и при отключении
        # клиента: очищаем очередь и предотвращаем утечку подписок
        finally:
            events.unsubscribe(oid, queue)


# Ошибки без известного доменного кода маскируем от клиента:
# внутренние детали сервера не должны попадать в GraphQL-ответ.
class SafeSchema(strawberry.Schema):
    def process_errors(self, errors, execution_context=None):
        for error in errors:

            if error.original_error is not None and not error.extensions.get("code"):
                log.error("Внутренняя ошибка GraphQL", exc_info=error.original_error)
                error.message = "Internal error"
                error.extensions = {"code": "INTERNAL_ERROR"}
        super().process_errors(errors, execution_context)


# Собираем три корневые точки входа в одну GraphQL-схему.
schema = SafeSchema(query=Query, mutation=Mutation, subscription=Subscription)
