-- Все экземпляры работают с одной строкой visits в общей таблице счётчиков
CREATE TABLE IF NOT EXISTS counters (
    -- Имя служит ключом строки, поэтому для visits возможен только один счётчик
    name text PRIMARY KEY,
    value bigint NOT NULL DEFAULT 0
);

-- При первом запуске создаём счётчик со значением 0
-- Если строка уже есть, ON CONFLICT оставляет её значение
INSERT INTO counters (name, value) VALUES ('visits', 0)
ON CONFLICT (name) DO NOTHING;

-- job_runs хранит одну запись за интервал
-- slot — начало интервала, instance_id — кто выполнил задачу
CREATE TABLE IF NOT EXISTS job_runs (
    slot bigint PRIMARY KEY,
    instance_id text NOT NULL,
    -- База записывает время вставки автоматически
    started_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
