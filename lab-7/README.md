# Лабораторная работа № 7 «Масштабирование ПО»

В архиве находятся Flask-сервис, Flask-балансировщик, SQL-схема, конфигурация Docker и сценарий проверки.

## Разделы I–V. Запуск процессов на хосте

Требуются Python 3.12, Docker с Compose и свободные порты 5432, 5001–5003 и 8000. Команды для PowerShell из каталога проекта:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-service.txt -r requirements-balancer.txt
.\.venv\Scripts\python.exe -u verify.py local 2>&1 | Tee-Object -FilePath local.log
```

Если порт 5432 занят, перед запуском укажите свободный порт, например `$env:POSTGRES_HOST_PORT = '55437'`. 
Для параллельного запуска с контейнерным стендом можно задать локальному балансировщику `$env:BALANCER_HOST_PORT = '8001'` в отдельном окне PowerShell.

Сценарий запускает PostgreSQL 16 в Compose, поднимает три процесса сервиса и балансировщик, проводит проверки и при выходе останавливает свой стенд. На периодическую задачу отводится 12 полных интервалов по 10 секунд и два дополнительных интервала после отказа. Строки `RESULT` содержат фактические ответы и выгрузки PostgreSQL.

## Раздел VI. Docker Compose

Чтобы повторить проверки всех разделов в контейнерах:

```powershell
python -u verify.py compose 2>&1 | Tee-Object -FilePath compose.log
```

Чтобы запустить стенд и самостоятельно отправлять запросы:

```powershell
docker compose up --build -d
docker compose ps
Invoke-RestMethod http://127.0.0.1:8000/instances
1..9 | ForEach-Object { Invoke-RestMethod http://127.0.0.1:8000/process }
Invoke-RestMethod http://127.0.0.1:8000/visits -Method Post
Invoke-RestMethod http://127.0.0.1:8000/visits
docker compose exec -T postgres psql -U lab -d lab7 -c "SELECT slot, instance_id, started_at FROM job_runs ORDER BY slot;"
docker compose down
```

По умолчанию счётчик хранится в PostgreSQL, а периодическая задача включена. Сценарий проверки начинает с режима памяти и переключает режимы самостоятельно. Три контейнера используют один образ сервиса и слушают порт 5000 каждый в собственной сетевой изоляции. С хоста опубликован только порт 8000 на loopback. Том PostgreSQL сохраняется при остановке стенда.

### API управления пулом

```powershell
Invoke-RestMethod http://127.0.0.1:8000/instances -Method Post -ContentType 'application/json' -Body '{"host":"service4","port":5000}'
Invoke-RestMethod http://127.0.0.1:8000/instances/service4:5000 -Method Delete
```

Добавленный адрес проверяется ближайшим циклом health check. Пул хранится в памяти балансировщика и восстанавливается из `UPSTREAMS` при перезапуске.

## Проверка с отдельным PostgreSQL

Режим `native` использует существующую тестовую базу PostgreSQL на хосте. Сценарий создаёт таблицы и обнуляет счётчик `visits` в указанной базе. Укажите выделенную для лабораторной базу и путь к `psql`.

```powershell
$env:DATABASE_URL = 'postgresql://lab@127.0.0.1:55437/lab7'
$env:PSQL = 'C:\path\to\psql.exe'
.\.venv\Scripts\python.exe -u verify.py native
```

## Протоколы

Файлы в `results/` содержат фактические ответы HTTP, результаты SQL-запросов и сообщения фоновых задач для записанных прогонов.
