# Слой событий: уведомляет подписчиков конкретного заказа
import asyncio
from collections import defaultdict
from dataclasses import dataclass

from app.db import OrderStatus


# Событие несёт только ID и новый статус; frozen запрещает случайно изменить уже разосланное уведомление.
@dataclass(frozen=True)
class OrderStatusChanged:
    order_id: int
    status: OrderStatus


# Для каждого order_id хранится множество очередей — по одной на клиента, оформившего подписку на этот заказ.
_queues: dict[int, set[asyncio.Queue]] = defaultdict(set)


# При новом WebSocket-подключении заводим личную очередь клиента
def subscribe(order_id: int) -> asyncio.Queue:
    queue = asyncio.Queue()
    _queues[order_id].add(queue)
    return queue


# При разрыве связи очищаем подписку, чтобы не накапливать очереди
def unsubscribe(order_id: int, queue: asyncio.Queue) -> None:
    queues = _queues.get(order_id)
    if queues is not None:
        queues.discard(queue)
        if not queues:
            del _queues[order_id]


# Рассылаем изменение всем клиентам, подписанным на этот заказ
# put_nowait не блокирует бизнес-операцию доставки
def publish(event: OrderStatusChanged) -> None:
    for queue in tuple(_queues.get(event.order_id, ())):
        queue.put_nowait(event)
