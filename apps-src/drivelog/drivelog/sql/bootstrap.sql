CREATE SCHEMA IF NOT EXISTS drivelog;

CREATE TABLE IF NOT EXISTS drivelog.drivers (
    id         serial PRIMARY KEY,
    name       text UNIQUE NOT NULL,
    is_student boolean NOT NULL DEFAULT false
);

-- teslamate_drive_id holds the drive id within `source` ('teslamate' or 'bouncie');
-- the name is kept from before Bouncie existed to avoid a rename migration.
CREATE TABLE IF NOT EXISTS drivelog.drive_tags (
    source             text NOT NULL DEFAULT 'teslamate',
    teslamate_drive_id bigint NOT NULL,
    driver_id          integer REFERENCES drivelog.drivers (id),
    tagged_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source, teslamate_drive_id)
);

-- Migrate tables created before `source` existed. No-ops once migrated.
ALTER TABLE drivelog.drive_tags ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'teslamate';
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_index i
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
        WHERE i.indrelid = 'drivelog.drive_tags'::regclass AND i.indisprimary AND a.attname = 'source'
    ) THEN
        ALTER TABLE drivelog.drive_tags DROP CONSTRAINT drive_tags_pkey;
        ALTER TABLE drivelog.drive_tags ADD PRIMARY KEY (source, teslamate_drive_id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS drivelog.bouncie_trips (
    id          bigserial PRIMARY KEY,
    trip_key    text UNIQUE NOT NULL,
    car_id      integer NOT NULL,
    car_name    text,
    start_date  timestamp NOT NULL,
    end_date    timestamp NOT NULL,
    start_lat   float8,
    start_lon   float8,
    start_label text,
    end_label   text
);

CREATE TABLE IF NOT EXISTS drivelog.settings (
    key   text PRIMARY KEY,
    value text
);
