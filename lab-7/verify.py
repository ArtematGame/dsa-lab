import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import Request, urlopen

IDS = ["instance-1", "instance-2", "instance-3"]
BALANCER_PORT = os.environ.get("BALANCER_HOST_PORT", "8000")
BASE = f"http://127.0.0.1:{BALANCER_PORT}"
ROOT = Path(__file__).resolve().parent
LAB_ENV = dict(os.environ, PYTHONUNBUFFERED="1")
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("mode", choices=["local", "compose", "native"])
mode = parser.parse_args().mode
local = mode != "compose"
native = mode == "native"
postgres_port = os.environ.get("POSTGRES_HOST_PORT", "5432")
native_url = os.environ.get("DATABASE_URL", "postgresql://lab@127.0.0.1:55437/lab7")
# Для каждого режима создаём свой проект Docker и свой том
# В local в Docker только база, в compose — всё приложение
compose = ["docker", "compose", "-p", f"lab7-{mode}", "-f", "docker-compose.yml"]
if local:
    compose += ["-f", "compose.host.yml"]
processes = {}


# Запускаем команду Compose из папки проекта, при ошибке прерываем проверку
def run(*args, capture=False, **env):
    result = subprocess.run(compose + list(args), cwd=ROOT, check=True,
                            env=dict(LAB_ENV, **env), encoding="utf-8", capture_output=capture)
    return result.stdout.strip() if capture else None


# Читаем записи через psql, чтобы проверить, что реально сохранилось в базе
def sql(statement):
    if native:
        return subprocess.check_output(
            [os.environ.get("PSQL", "psql"), "-v", "ON_ERROR_STOP=1",
             "-Atc", statement, native_url], text=True
        ).strip()
    return run("exec", "-T", "postgres", "psql", "-U", "lab", "-d", "lab7",
               "-v", "ON_ERROR_STOP=1", "-Atc", statement, capture=True)


# Посылаем запросы через балансировщик, как обычный клиент
def http(path, method="GET", data=None):
    body = None if data is None else json.dumps(data).encode()
    request = Request(BASE + path, data=body, method=method,
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=5) as response:
        return response.status, json.load(response) if response.status != 204 else None


# После остановки или запуска ждём, пока балансировщик обновит список /instances
def ready(total, missing=None):
    until = time.monotonic() + 60
    while time.monotonic() < until:
        try:
            rows = http("/instances")[1]
            active = [row for row in rows if row["available"]]
            if len(active) == total and (missing is None or any(
                (r["host"], r["port"]) == missing and not r["available"] for r in rows
            )):
                return rows
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"Expected {total} healthy instances")


def start_local(name, script, **env):
    processes[name] = subprocess.Popen([sys.executable, "-u", script],
                                      cwd=ROOT, env=dict(LAB_ENV, **env))


def stop_local(name):
    process = processes.pop(name)
    process.terminate()
    process.wait(timeout=10)


# В local запускаем выбранные процессы по портам 5001–5003 
# В compose пересоздаём только выбранные сервисы с новыми настройками
def start_services(counter, jobs, indices=range(3)):
    if local:
        for i in indices:
            start_local(IDS[i], "service.py", INSTANCE_ID=IDS[i], PORT=str(5001+i),
                        DATABASE_URL=native_url if native else f"postgresql://lab:lab@127.0.0.1:{postgres_port}/lab7",
                        COUNTER_MODE=counter, JOBS_ENABLED=jobs)
    else:
        run("up", "-d", "--no-deps", "--force-recreate",
            *(f"service{i+1}" for i in indices), COUNTER_MODE=counter, JOBS_ENABLED=jobs)


def stop_services(indices):
    if local:
        for i in indices:
            stop_local(IDS[i])
    else:
        run("stop", *(f"service{i+1}" for i in indices))


def get_ids(count):
    return [http("/process")[1]["instance_id"] for _ in range(count)]


def visits():
    return [http("/visits")[1] for _ in range(3)]


# Делаем 30 прибавлений, потом по одному чтению с каждого экземпляра
def visit_test():
    for _ in range(30):
        assert http("/visits", "POST")[0] == 200
    return visits()


# Префикс RESULT отделяет проверенные факты от обычных логов Flask и Docker
def record(label, value):
    print("RESULT " + json.dumps({"check": label, "value": value}), flush=True)


# Берём записи от first включительно до end, не включая end
# psql отдаёт данные без заголовков, столбцы разделены вертикальной чертой
def job_rows(first, end):
    statement = (
        "SELECT slot, instance_id, started_at FROM job_runs "
        f"WHERE slot >= {first} AND slot < {end} ORDER BY slot"
    )
    rows = []
    for line in sql(statement).splitlines():
        slot, instance, started = line.split("|")
        rows.append({"slot": int(slot), "instance_id": instance, "started_at": started})
    return rows


# Сначала поднимаем стенд, все экземпляры стартуют со счётчиком в памяти
def start_lab():
    if not native:
        run("config", "--quiet")
    if local:
        if not native:
            run("up", "-d", "--wait", "postgres")
        record("postgres_version", sql("SHOW server_version"))
        if native:
            sql((ROOT / "init.sql").read_text())
        start_services("memory", "0")
        start_local("balancer", "balancer.py", PORT=BALANCER_PORT,
                    UPSTREAMS="127.0.0.1:5001,127.0.0.1:5002,127.0.0.1:5003")
    else:
        run("up", "-d", "--build", COUNTER_MODE="memory", JOBS_ENABLED="0")
        record("published_ports", run("ps", capture=True))
        ready(3)
        record("postgres_version", sql("SHOW server_version"))


# Проверяем порядок запросов, управление пулом, остановку и возврат экземпляра
def check_balancing():
    record("initial_pool", ready(3))
    # Девять запросов дают три полных круга по трём экземплярам
    rr = get_ids(9)
    assert rr == IDS * 3, rr
    record("round_robin_9", rr)

    assert http("/instances", "POST", {"host": "127.0.0.1", "port": 5999})[0] == 201
    assert len(http("/instances")[1]) == 4
    assert http("/instances/127.0.0.1:5999", "DELETE")[0] == 204
    assert len(http("/instances")[1]) == 3
    record("pool_api", ["POST 201", "DELETE 204"])

    address = ("127.0.0.1", 5002) if local else ("service2", 5000)
    stop_services([1])
    record("pool_after_stop", ready(2, address))
    # После остановки порядок может начаться с любого из двух оставшихся экземпляров
    # Проверяем, что дальше они чередуются
    remaining = get_ids(6)
    assert set(remaining[:2]) == {IDS[0], IDS[2]} and remaining == remaining[:2] * 3, remaining
    record("requests_after_stop", remaining)
    start_services("memory", "0", [1])
    record("pool_after_restore", ready(3))
    restored = get_ids(6)
    assert set(restored[:3]) == set(IDS) and restored == restored[:3] * 2, restored
    record("requests_after_restore", restored)



# Сравниваем память и БД, затем проверяем значение после перезапуска
def check_counter():
    result = visit_test()
    assert {row["instance_id"] for row in result} == set(IDS)
    assert [row["visits"] for row in result] == [10, 10, 10], result
    record("memory_counter", result)
    # При смене режима сначала ждём исключения всех старых процессов из пула
    # Только затем обнуляем БД и запускаем экземпляры с новым источником данных
    stop_services(range(3))
    ready(0)
    sql("UPDATE counters SET value = 0 WHERE name = 'visits'")
    start_services("postgres", "0")
    ready(3)
    result = visit_test()
    assert {row["instance_id"] for row in result} == set(IDS)
    assert [row["visits"] for row in result] == [30, 30, 30], result
    record("postgres_counter", result)

    stop_services(range(3))
    ready(0)
    # Перезапускаем экземпляры без обнуления счётчика 
    # Следующие GET проверяют сохранность значения и не прибавляют посещения
    start_services("postgres", "1")
    ready(3)
    result = visits()
    assert {row["instance_id"] for row in result} == set(IDS)
    assert [row["visits"] for row in result] == [30, 30, 30], result
    record("counter_after_restart", result)



# Проверяем выполнение задачи за две минуты и смену исполнителя после отказа
def check_jobs():
    # Берём 12 полных интервалов подряд, чтобы заметить пропуск хотя бы одного
    first = (int(time.time()) // 10 + 1) * 10
    end = first + 120
    print("Observing 12 complete ten-second intervals", flush=True)
    time.sleep(max(0, end - time.time()))
    rows = job_rows(first, end)
    assert [row["slot"] for row in rows] == list(range(first, end, 10)), rows
    record("job_runs_12_slots", rows)
    # Перед остановкой читаем самую свежую запись, по ней узнаём последнего исполнителя
    last, = sql("SELECT instance_id FROM job_runs ORDER BY slot DESC LIMIT 1").splitlines()
    stop_services([IDS.index(last)])
    # После остановки начинаем проверку со следующего полного интервала
    after = (int(time.time()) // 10 + 1) * 10
    time.sleep(max(0, after + 20 - time.time()))
    rows = job_rows(after, after + 20)
    assert [row["slot"] for row in rows] == [after, after + 10], rows
    assert all(row["instance_id"] != last for row in rows), rows
    record("job_failover", {"stopped": last, "runs": rows})



def main():
    start_lab()
    check_balancing()
    check_counter()
    check_jobs()
    print("ALL CHECKS PASSED", flush=True)


if __name__ == "__main__":
    try:
        main()
    finally:
        # Останавливаем тестовое приложение даже при ошибке, данные базы остаются в томе
        if local:
            for name in list(processes):
                stop_local(name)
        if not native:
            run("stop")
