CREATE TABLE IF NOT EXISTS counters (
    name text PRIMARY KEY,
    value bigint NOT NULL DEFAULT 0
);

-- При повторном применении схемы существующее значение visits сохраняется.
INSERT INTO counters (name, value) VALUES ('visits', 0)
ON CONFLICT (name) DO NOTHING;

-- Ключ slot хранит Unix-время начала интервала и запрещает повторную запись.
-- started_at хранит фактическое время выполнения, которое может отличаться от границы.
CREATE TABLE IF NOT EXISTS job_runs (
    slot bigint PRIMARY KEY,
    instance_id text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
