# Балансировщик Flask
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import requests
from flask import Flask, Response, jsonify, request

app = Flask(__name__)
# В списке остаются и работающие, и временно недоступные адреса
# Мьютекс защищает список и номер следующего запроса от одновременных изменений
lock = threading.Lock()
pool = {}
# Счётчик хранится один на весь процесс балансировщика
# Каждый выбор получателя сдвигает его на единицу
cursor = 0
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "proxy-connection",
}


# Одна запись пула это адрес и последний результат опроса 
# Новый экземпляр изначально недоступен для ротации.
@dataclass
class Instance:
    host: str
    port: int
    available: bool = False

    @property
    def url(self):
        return f"http://{self.host}:{self.port}"


# Экземпляр доступен, если /health вернул 200
def healthy(instance):
    try:
        with requests.get(instance.url + "/health", timeout=1, allow_redirects=False) as response:
            return response.status_code == 200
    except requests.RequestException:
        return False


def poll_health():
    with ThreadPoolExecutor(max_workers=16) as workers:
        while True:
            # Начинаем проверки примерно раз в пять секунд
            # Из паузы вычитаем время, которое заняла сама проверка
            started = time.monotonic()
            with lock:
                snapshot = list(pool.items())
            # Проверяем адреса одновременно, пока другие запросы могут работать со списком
            # map даёт ответы в том же порядке, zip ставит каждый рядом с его адресом
            checks = workers.map(healthy, [instance for _, instance in snapshot])
            availability = list(checks)
            with lock:
                for (address, instance), available in zip(snapshot, availability):
                    # Если адрес успели удалить и добавить заново, старый ответ пропускаем
                    if pool.get(address) is instance:
                        instance.available = available
            time.sleep(max(0, 5 - (time.monotonic() - started)))


@app.get("/instances")
def instances():
    with lock:
        # Показываем весь список, включая недоступные экземпляры
        return jsonify([vars(instance).copy() for instance in pool.values()])


@app.post("/instances")
def add_instance():
    # Ждём JSON с host и port, при неверном формате возвращаем 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="expected JSON object"), 400
    host = data.get("host")
    port = data.get("port")
    if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host):
        return jsonify(error="invalid host"), 400
    if type(port) is not int or not 1 <= port <= 65535:
        return jsonify(error="invalid port"), 400

    host = host.lower()
    address = (host, port)
    with lock:
        # Проверяем дубликат и добавляем адрес под одним мьютексом
        if address in pool:
            return jsonify(error="instance already exists"), 409
        # Новый адрес попадёт в ротацию после первого успешного health check
        pool[address] = Instance(host, port)
    return jsonify(host=host, port=port, available=False), 201


# Удаляем запись целиком и фоновые проверки перестают обращаться к этому адресу.
@app.delete("/instances/<host>:<int:port>")
def delete_instance(host, port):
    with lock:
        if pool.pop((host.lower(), port), None) is None:
            return jsonify(error="instance not found"), 404
    return "", 204


def forwarded_headers(headers, excluded):
    # Connection может перечислять дополнительные заголовки, которые нельзя передавать дальше
    # excluded содержит исключения для конкретного запроса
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
        # Остаток от деления даёт индекс в списке: для трёх адресов 0, 1, 2, снова 0
        index = cursor % len(active)
        instance = active[index]
        cursor += 1

    # Отпускаем мьютекс перед HTTP-запросом, чтобы не задерживать других клиентов
    url = instance.url + request.full_path
    headers = dict(forwarded_headers(request.headers, {"host", "content-length"}))
    try:
        with requests.request(
            request.method,
            url,
            headers=headers,
            data=request.get_data(),
            # До 1 секунды на подключение и до 5 секунд на ожидание данных
            timeout=(1, 5),
            allow_redirects=False,
            stream=True,
        ) as upstream:
            # Передаём байты ответа как есть, чтобы совпало с указанным способом сжатия
            # Код ответа тоже берём у экземпляра
            response_headers = forwarded_headers(upstream.raw.headers, set())
            return Response(upstream.raw.read(), upstream.status_code, response_headers)
    except requests.RequestException:
        # Если выбранный экземпляр не ответил, возвращаем 502
        # POST автоматически не повторяем, потому что он мог уже изменить данные
        return jsonify(error="upstream request failed"), 502


if __name__ == "__main__":
    # UPSTREAMS содержит адреса хоста или DNS-имена контейнеров в сети Compose
    addresses = os.environ.get("UPSTREAMS", "127.0.0.1:5001,127.0.0.1:5002,127.0.0.1:5003")
    for address in addresses.split(","):
        host, port = address.rsplit(":", 1)
        instance = Instance(host, int(port))
        pool[host, instance.port] = instance
    # Фоновый опрос работает независимо от HTTP-сервера. Отключённый reloader предотвращает запуск второй копии опроса.
    threading.Thread(target=poll_health, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False, use_reloader=False)
