import logging
import os
import threading
import time

import psycopg
from flask import Flask, jsonify, request

app = Flask(__name__)
# INSTANCE_ID различает копии сервиса, PORT задаёт порт, COUNTER_MODE выбирает хранилище
INSTANCE_ID = os.environ.get("INSTANCE_ID", "instance-1")
# Числа из окружения приходят строками Flask получает порт как целое число
PORT = int(os.environ.get("PORT", "5001"))
# В Compose все три экземпляра используют одну строку подключения и видят общий счётчик
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://lab:lab@127.0.0.1:5432/lab7")
COUNTER_MODE = os.environ.get("COUNTER_MODE", "postgres")
JOBS_ENABLED = os.environ.get("JOBS_ENABLED", "1") == "1"
# Ключ идентифицирует задачу в PostgreSQL, INTERVAL задаёт длину одного слота в секундах
JOB_KEY = 7001
INTERVAL = 10
visits = 0
counter_lock = threading.Lock()
READ_VISITS = "SELECT value FROM counters WHERE name = 'visits'"
INCREMENT_VISITS = "UPDATE counters SET value = value + 1 WHERE name = 'visits' RETURNING value"

if COUNTER_MODE not in {"memory", "postgres"}:
    raise ValueError("COUNTER_MODE must be memory or postgres")


# Открываем соединение с базой, первый SQL-запрос начинает транзакцию
# COMMIT сохраняет изменения, ROLLBACK отменяет их
def connect():
    # Ждём подключения к базе до трёх секунд
    return psycopg.connect(DATABASE_URL, connect_timeout=3)


# Пробуем прочитать счётчик из базы
# Ответ 503 сообщает балансировщику, что экземпляру пока нельзя отправлять запросы
@app.get("/health")
def health():
    if COUNTER_MODE == "postgres":
        try:
            with connect() as db:
                # Пробное чтение проверяет доступность БД и таблицы
                row = db.execute(READ_VISITS).fetchone()
                if row is None:
                    return jsonify(status="unavailable", instance_id=INSTANCE_ID), 503
        except psycopg.Error:
            return jsonify(status="unavailable", instance_id=INSTANCE_ID), 503
    return jsonify(status="ok", instance_id=INSTANCE_ID)


# маршрут позволяет увидеть выбор балансировщика, не меняя счётчик
@app.get("/process")
def process():
    return jsonify(instance_id=INSTANCE_ID)


def memory_counter(increment):
    global visits
    # У каждого процесса свой счётчик
    # Мьютекс даёт менять это число только одному потоку за раз
    with counter_lock:
        if increment:
            visits += 1
        return visits


def postgres_counter(increment):
    # GET читает число, POST прибавляет единицу и сразу получает результат через RETURNING
    # Если два POST пришли вместе, база выполнит прибавления по очереди
    query = INCREMENT_VISITS if increment else READ_VISITS
    with connect() as db:
        row = db.execute(query).fetchone()
        if row is None:
            raise psycopg.Error("Missing visits counter")
        # fetchone возвращает строку вроде (8,), из неё берём число 8
        return row[0]


@app.route("/visits", methods=["GET", "POST"])
def visit():
    # Выбираем, где взять число — из памяти процесса или из общей базы
    increment = request.method == "POST"
    if COUNTER_MODE == "memory":
        value = memory_counter(increment)
    else:
        try:
            value = postgres_counter(increment)
        except psycopg.Error:
            app.logger.exception("Counter query failed")
            return jsonify(error="database unavailable", instance_id=INSTANCE_ID), 503
    # При POST с PostgreSQL к этому моменту база уже сохранила новое число
    return jsonify(instance_id=INSTANCE_ID, visits=value)


def run_job(slot):
    # Держим блокировку, пока проверяем интервал и сохраняем запись
    # База сама отпустит её при сохранении или отмене изменений
    with connect() as db:
        # Все экземпляры просят одну блокировку с ключом 7001
        # Драйвер подставит JOB_KEY вместо %s
        lock_result = db.execute(
            "SELECT pg_try_advisory_xact_lock(%s::bigint)", (JOB_KEY,)
        ).fetchone()
        if not lock_result[0]:
            app.logger.info("%s: slot %s skipped (lock busy)", INSTANCE_ID, slot)
            return

        # Другой экземпляр мог уже закончить задачу и отпустить блокировку
        # Поэтому проверяем запись за этот интервал: (1,) — есть, None — пока нет
        completed = db.execute("SELECT 1 FROM job_runs WHERE slot = %s", (slot,)).fetchone()
        if completed is not None:
            app.logger.info("%s: slot %s skipped (already completed)", INSTANCE_ID, slot)
            return

        # Читаем число посещений для лога, в job_runs записываем интервал и имя исполнителя
        value = db.execute(READ_VISITS).fetchone()[0]
        db.execute("INSERT INTO job_runs (slot, instance_id) VALUES (%s, %s)", (slot, INSTANCE_ID))
    # Сообщаем об успехе только после фиксации INSERT
    app.logger.info("%s: slot %s committed, visits=%s", INSTANCE_ID, slot, value)


def job_loop():
    # Все экземпляры используют одни и те же границы: 0, 10, 20 секунд и так далее
    # slot — время начала такого интервала
    slot = (int(time.time()) // INTERVAL + 1) * INTERVAL
    while True:
        now = time.time()
        remaining = slot - now
        if remaining > 0:
            # Если проснулись раньше границы, ждём остаток и проверяем часы снова
            time.sleep(remaining)
            continue

        # При позднем пробуждении берём текущий интервал
        slot = int(now) // INTERVAL * INTERVAL
        try:
            run_job(slot)
        except psycopg.Error:
            app.logger.exception("Job transaction failed")
        # После попытки ждём следующей границы, даже если блокировку взял кто-то другой
        slot += INTERVAL

if __name__ == "__main__":
    app.logger.setLevel(logging.INFO)
    # Фоновый поток завершается вместе с процессом 
    # Отключённый reloader исключает повторный запуск потока дочерним процессом Flask
    if JOBS_ENABLED:
        threading.Thread(target=job_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)
