# db: единый источник структуры БД и операций чтения.
import enum
import os
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, Enum, ForeignKey, Integer, Numeric, String, UniqueConstraint, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


# Состояния заказа из таблицы 2 методички
# передаются в GraphQL и сохраняются в PostgreSQL
class OrderStatus(str, enum.Enum):
    CREATED = "CREATED"
    ACCEPTED = "ACCEPTED"
    READY = "READY"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"


# Базовый класс SQLAlchemy: через metadata регистрируются все четыре таблицы, которые создаёт приложение при запуске
class Base(DeclarativeBase):
    pass


# Ресторан: один ресторан может иметь множество блюд и заказов
class RestaurantRow(Base):
    __tablename__ = "restaurants"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    address: Mapped[str] = mapped_column(String(300))


# Блюдо привязано к конкретному ресторану внешним ключом.
# Проверка цены на уровне БД не допускает отрицательные значения
class DishRow(Base):
    __tablename__ = "dishes"
    __table_args__ = (CheckConstraint("price >= 0"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    restaurant_id: Mapped[int] = mapped_column(ForeignKey("restaurants.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))


# Заказ хранит адрес, клиента, состояние и зафиксированную сумму
# Причина отмены nullable не существует для обычного заказа
class OrderRow(Base):
    __tablename__ = "orders"
    __table_args__ = (CheckConstraint("total >= 0"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    restaurant_id: Mapped[int] = mapped_column(ForeignKey("restaurants.id"))
    customer_name: Mapped[str] = mapped_column(String(200))
    delivery_address: Mapped[str] = mapped_column(String(300))
    status: Mapped[OrderStatus] = mapped_column(Enum(OrderStatus), index=True)
    cancel_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    total: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)


# Позиция связывает заказ с блюдом и сохраняет цену на момент оформления, тоесть последующее изменение меню не меняет старый чек.
class OrderItemRow(Base):
    __tablename__ = "order_items"
# Один и тот же товар нельзя повторить в двух строках заказа
    __table_args__ = (
        UniqueConstraint("order_id", "dish_id"),
        CheckConstraint("quantity BETWEEN 1 AND 20"),
        CheckConstraint("price >= 0"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    dish_id: Mapped[int] = mapped_column(ForeignKey("dishes.id"))
    quantity: Mapped[int] = mapped_column(Integer)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))


# echo=True печатает SQL и нужен для сравнения N+1 / DataLoader
engine = create_async_engine(os.environ["DATABASE_URL"], echo=True)
# После commit ORM-объекты остаются доступны обработчику GraphQL
Session = async_sessionmaker(engine, expire_on_commit=False)


# При старте создаём отсутствующие таблицы через metadata.create_all
# run_sync адаптирует синхронную DDL-операцию к async соединению
async def create_tables():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)


# Вспомогательное чтение одного объекта по первичному ключу
# session.get делает запрос при отсутствии объекта в текущей сессии
async def _one(model, key):
    async with Session() as session:
        return await session.get(model, key)


async def get_restaurant(id: int):
    return await _one(RestaurantRow, id)


# Поиск блюда для поля OrderItem.dish
async def get_dish(id: int):
    return await _one(DishRow, id)


# Поиск заказа по ID при отсутствии возвращается None
async def get_order(id: int):
    return await _one(OrderRow, id)


# Выполняет один SELECT и возвращает ORM-объекты списком
async def _rows(statement):
    async with Session() as session:
        return list((await session.scalars(statement)).all())


# Позиции одного заказа
async def get_items(order_id: int):
    return await _rows(select(OrderItemRow).where(OrderItemRow.order_id == order_id).order_by(OrderItemRow.id))


# Меню выбранного ресторана
async def list_dishes(restaurant_id: int):
    return await _rows(select(DishRow).where(DishRow.restaurant_id == restaurant_id).order_by(DishRow.id))


# Пакетное получение ресторанов одним SQL IN (...)
# Словарь позволяет восстановить порядок ключей в DataLoader
async def get_restaurants(ids: list[int]):
    return {r.id: r for r in await _rows(select(RestaurantRow).where(RestaurantRow.id.in_(ids)))}


# Пакетно загружаем блюда сразу для многих позиций заказов
async def get_dishes(ids: list[int]):
    return {r.id: r for r in await _rows(select(DishRow).where(DishRow.id.in_(ids)))}


# Все позиции выбранных заказов одним запросом вместо запроса для каждого заказа
async def get_items_by_orders(order_ids: list[int]):
    result = {key: [] for key in order_ids}
    for row in await _rows(select(OrderItemRow).where(OrderItemRow.order_id.in_(order_ids)).order_by(OrderItemRow.id)):
        result[row.order_id].append(row)
    return result


# Если status не передан, выводим все заказы; иначе фильтруем и новые заказы идут первыми
async def list_orders(status: OrderStatus | None = None):
    statement = select(OrderRow).order_by(OrderRow.created_at.desc(), OrderRow.id.desc())
    if status is not None:
        statement = statement.where(OrderRow.status == status)
    return await _rows(statement)


# Список ресторанов для корневого GraphQL-запроса restaurants
async def list_restaurants():
    return await _rows(select(RestaurantRow).order_by(RestaurantRow.id))
