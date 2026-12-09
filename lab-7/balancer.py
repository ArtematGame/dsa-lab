# Балансировщик Flask: выбирает доступный экземпляр и передаёт ему HTTP-запрос.

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import requests
from flask import Flask, Response, jsonify, request

app = Flask(__name__)
# В пуле остаются зарегистрированные адреса, включая временно недоступные.
# Мьютекс защищает состав пула, отметки доступности и позицию Round Robin.
lock = threading.Lock()
pool = {}
cursor = 0
# Заголовки этого набора относятся к отдельному HTTP-соединению.
# На участке от прокси до сервиса соединение создаётся заново.
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "proxy-connection",
}


@dataclass
class Instance:
    host: str
    port: int
    available: bool = False

    @property
    def url(self):
        return f"http://{self.host}:{self.port}"


# Доступность подтверждает ровно HTTP 200 по /health. Редиректы
# не обходятся, а таймаут ограничивает ожидание ответа от одного адреса.
def healthy(instance):
    try:
        with requests.get(instance.url + "/health", timeout=1, allow_redirects=False) as response:
            return response.status_code == 200
    except requests.RequestException:
        return False


def poll_health():
    with ThreadPoolExecutor(max_workers=16) as workers:
        while True:
            # Интервал измеряется монотонными часами. Из пяти секунд вычитаем
            # время проверки, чтобы задержки HTTP не накапливались от цикла к циклу.
            started = time.monotonic()
            with lock:
                snapshot = list(pool.items())
            # Сетевые запросы выполняются параллельно по снимку пула, без удержания
            # мьютекса. В это время маршруты /instances и проксирование продолжают работать.
            availability = workers.map(healthy, (instance for _, instance in snapshot))
            for (key, instance), available in zip(snapshot, availability):
                with lock:
                    # Сверяем сам объект. Если адрес успели удалить и добавить заново,
                    # старый ответ /health не изменит состояние новой записи.
                    if pool.get(key) is instance:
                        instance.available = available
            time.sleep(max(0, 5 - (time.monotonic() - started)))


@app.get("/instances")
def instances():
    with lock:
        # Клиент получает снимок всех записей, включая адреса вне активной ротации.
        return jsonify([vars(instance).copy() for instance in pool.values()])


@app.post("/instances")
def add_instance():
    import re

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="expected JSON object"), 400
    host, port = data.get("host"), data.get("port")
    if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host):
        return jsonify(error="invalid host"), 400
    host = host.lower()
    if type(port) is not int or not 1 <= port <= 65535:
        return jsonify(error="invalid port"), 400
    # Адрес добавляется с available=false. В ротацию он попадёт
    # только после первого успешного фонового health check.
    instance = Instance(host, port)
    with lock:
        if (host, port) in pool:
            return jsonify(error="instance already exists"), 409
        pool[host, port] = instance
    return jsonify(host=host, port=port, available=False), 201


# Удаляем запись целиком: фоновые проверки перестают обращаться к этому адресу.
@app.delete("/instances/<host>:<int:port>")
def delete_instance(host, port):
    with lock:
        if pool.pop((host.lower(), port), None) is None:
            return jsonify(error="instance not found"), 404
    return "", 204


def forwarded_headers(headers, excluded):
    # Connection может перечислять дополнительные заголовки, которые нельзя
    # передавать дальше. excluded содержит исключения для конкретного запроса.
    connection_tokens = {item.strip().lower() for item in headers.get("Connection", "").split(",")}
    return [(key, value) for key, value in headers.items()
            if key.lower() not in HOP_HEADERS | excluded | connection_tokens]


@app.route("/", defaults={"path": ""}, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
           provide_automatic_options=False)
@app.route("/<path:path>", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
           provide_automatic_options=False)
def proxy(path):
    global cursor
    with lock:
        active = [instance for instance in pool.values() if instance.available]
        if not active:
            return jsonify(error="no available instances"), 503
        # Остаток от деления на текущий размер пула даёт индекс в ротации.
        # Выбор и сдвиг позиции атомарны относительно других клиентских запросов.
        instance = active[cursor % len(active)]
        cursor += 1
    # Сетевой вызов выполняется после освобождения мьютекса. requests формирует
    # Host и Content-Length для нового соединения, исходный путь сохраняет query string.
    try:
        with requests.request(
            request.method,
            instance.url + request.full_path,
            headers=dict(forwarded_headers(request.headers, {"host", "content-length"})),
            data=request.get_data(),
            timeout=(1, 5),
            allow_redirects=False,
            stream=True,
        ) as upstream:
            # Читаем тело без автоматической распаковки, чтобы переданный Content-Encoding
            # соответствовал байтам ответа. HTTP-статус экземпляра передаём клиенту.
            headers = forwarded_headers(upstream.raw.headers, set())
            return Response(upstream.raw.read(), upstream.status_code, headers)
    except requests.RequestException:
        # Если экземпляр перестал отвечать после выбора, клиент получает 502.
        # Автоматического повтора POST нет, поскольку изменение могло уже произойти.
        return jsonify(error="upstream request failed"), 502


if __name__ == "__main__":
    # UPSTREAMS содержит адреса хоста или DNS-имена контейнеров в сети Compose.
    addresses = os.environ.get("UPSTREAMS", "127.0.0.1:5001,127.0.0.1:5002,127.0.0.1:5003")
    for address in addresses.split(","):
        host, port = address.rsplit(":", 1)
        instance = Instance(host, int(port))
        pool[host, instance.port] = instance
    threading.Thread(target=poll_health, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False, use_reloader=False)
