# Сервис Flask: обслуживает /visits и участвует в выборе исполнителя фоновой задачи.

import os
import threading
import time

import psycopg
from flask import Flask, jsonify, request

app = Flask(__name__)
# INSTANCE_ID различает копии сервиса. PORT задаёт порт, COUNTER_MODE выбирает хранилище.
INSTANCE_ID = os.environ.get("INSTANCE_ID", "instance-1")
PORT = int(os.environ.get("PORT", "5001"))
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://lab:lab@127.0.0.1:5432/lab7")
MODE = os.environ.get("COUNTER_MODE", "postgres")
JOBS = os.environ.get("JOBS_ENABLED", "1") == "1"
JOB_KEY = 7001
INTERVAL = 10
visits = 0
counter_lock = threading.Lock()

if MODE not in {"memory", "postgres"}:
    raise ValueError("COUNTER_MODE must be memory or postgres")


# Открываем отдельное соединение на операцию. При выходе из with
# psycopg фиксирует транзакцию или откатывает её при исключении, затем закрывает соединение.
def connect():
    return psycopg.connect(DATABASE_URL, connect_timeout=3)


# В режиме PostgreSQL доступность Flask зависит и от возможности прочитать
# счётчик. Ответ 503 даёт балансировщику основание убрать экземпляр из ротации.
@app.get("/health")
def health():
    if MODE == "postgres":
        try:
            with connect() as db:
                db.execute("SELECT value FROM counters WHERE name = 'visits'").fetchone()
        except psycopg.Error:
            return jsonify(status="unavailable", instance_id=INSTANCE_ID), 503
    return jsonify(status="ok", instance_id=INSTANCE_ID)


# Диагностический маршрут позволяет увидеть выбор балансировщика, не меняя счётчик.
@app.get("/process")
def process():
    return jsonify(instance_id=INSTANCE_ID)


@app.route("/visits", methods=["GET", "POST"])
def visit():
    global visits
    increment = request.method == "POST"
    if MODE == "memory":
        # Flask может обслуживать несколько запросов потоками одного процесса.
        # Мьютекс защищает локальное чтение и приращение. Между процессами память отдельная.
        with counter_lock:
            if increment:
                visits += 1
            value = visits
    else:
        try:
            with connect() as db:
                if increment:
                    # PostgreSQL сам сериализует изменения одной строки. Приращение и
                    # получение итогового значения идут одним UPDATE … RETURNING, без отдельного SELECT.
                    value, = db.execute(
                        "UPDATE counters SET value = value + 1 WHERE name = 'visits' RETURNING value"
                    ).fetchone()
                else:
                    value, = db.execute(
                        "SELECT value FROM counters WHERE name = 'visits'"
                    ).fetchone()
        except psycopg.Error:
            app.logger.exception("Counter query failed")
            return jsonify(error="database unavailable", instance_id=INSTANCE_ID), 503
    return jsonify(instance_id=INSTANCE_ID, visits=value)


def run_job(slot):
    with connect() as db:
        # Ключ 7001 общий для трёх экземпляров. Функция сразу возвращает false,
        # если право выполнения уже занято. PostgreSQL освобождает его при завершении транзакции.
        locked, = db.execute("SELECT pg_try_advisory_xact_lock(%s::bigint)", (JOB_KEY,)).fetchone()
        if not locked:
            app.logger.info("%s: slot %s skipped (lock busy)", INSTANCE_ID, slot)
            return
        # Транзакция другого экземпляра могла успеть завершиться и отпустить блокировку.
        # Поэтому проверяем запись интервала под блокировкой. PRIMARY KEY дополнительно защищает slot.
        if db.execute("SELECT 1 FROM job_runs WHERE slot = %s", (slot,)).fetchone():
            app.logger.info("%s: slot %s skipped (already completed)", INSTANCE_ID, slot)
            return
        # Сама задача считывает общий счётчик. Запись об исполнении фиксируется
        # в той же транзакции. Сообщение committed выводится после успешного выхода из with.
        value, = db.execute("SELECT value FROM counters WHERE name = 'visits'").fetchone()
        db.execute("INSERT INTO job_runs (slot, instance_id) VALUES (%s, %s)", (slot, INSTANCE_ID))
    app.logger.info("%s: slot %s committed, visits=%s", INSTANCE_ID, slot, value)


def job_loop():
    # Интервалы привязаны к границам Unix-времени. Даже при старте
    # контейнеров в разные моменты они конкурируют за один и тот же slot.
    slot = (int(time.time()) // INTERVAL + 1) * INTERVAL
    while True:
        now = time.time()
        remaining = slot - now
        if remaining > 0:
            # После сна заново сверяем время. При раннем пробуждении поток ждёт
            # остаток интервала, чтобы попытка не попала в предыдущий slot.
            time.sleep(remaining)
            continue

        # При позднем пробуждении берём текущий интервал. Старые интервалы не воспроизводятся.
        slot = int(now) // INTERVAL * INTERVAL
        try:
            run_job(slot)
        except psycopg.Error:
            app.logger.exception("Job transaction failed")
        slot += INTERVAL

if __name__ == "__main__":
    import logging

    app.logger.setLevel(logging.INFO)
    # Фоновый поток завершается вместе с процессом. Отключённый reloader
    # исключает повторный запуск потока дочерним процессом Flask.
    if JOBS:
        threading.Thread(target=job_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)
