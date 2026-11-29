CREATE TABLE historical_imports (
    import_id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name TEXT NOT NULL UNIQUE,
    competition_code TEXT NOT NULL,
    season TEXT NOT NULL,
    source_url TEXT NOT NULL,
    checksum_sha256 TEXT NOT NULL,
    imported_at_utc TEXT NOT NULL,
    rows_imported INTEGER NOT NULL
);

CREATE INDEX idx_hi_competition_season ON historical_imports(competition_code, season);

CREATE TABLE historical_results (
    match_id INTEGER PRIMARY KEY AUTOINCREMENT,
    competition_code TEXT NOT NULL,
    season TEXT NOT NULL,
    match_date_utc TEXT NOT NULL,
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    home_goals INTEGER NOT NULL CHECK(home_goals >= 0),
    away_goals INTEGER NOT NULL CHECK(away_goals >= 0),
    result TEXT NOT NULL CHECK(result IN ('H','D','A')),
    odds_open_home REAL CHECK(odds_open_home > 1.0),
    odds_open_draw REAL CHECK(odds_open_draw > 1.0),
    odds_open_away REAL CHECK(odds_open_away > 1.0),
    odds_close_home REAL CHECK(odds_close_home > 1.0),
    odds_close_draw REAL CHECK(odds_close_draw > 1.0),
    odds_close_away REAL CHECK(odds_close_away > 1.0),
    odds_open_available_at_utc TEXT,
    odds_close_available_at_utc TEXT,
    closing_source TEXT CHECK(closing_source IN ('pinnacle','bet365_fallback')),
    source_file TEXT NOT NULL,
    imported_at_utc TEXT NOT NULL,
    UNIQUE(competition_code, season, match_date_utc, home_team, away_team)
);

CREATE INDEX idx_hr_lookup ON historical_results(competition_code, match_date_utc);
CREATE INDEX idx_hr_teams ON historical_results(home_team, away_team);
CREATE INDEX idx_hr_season ON historical_results(competition_code, season);
