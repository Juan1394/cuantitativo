-- Full UTC instants allow exact rolling windows, including partial days.
CREATE TABLE validation_counter (
    date_utc TEXT PRIMARY KEY NOT NULL,
    total INTEGER NOT NULL DEFAULT 0 CHECK(total >= 0),
    rejected INTEGER NOT NULL DEFAULT 0 CHECK(rejected BETWEEN 0 AND total)
);
