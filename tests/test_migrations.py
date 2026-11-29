# REGLA: ningún test debe hardcodear la versión final; derivarla de list_migrations(MIGRATIONS_DIR).
import inspect
import shutil
import sqlite3
from pathlib import Path

import pytest

from src.db import get_connection
from src.migrations import apply_migrations, get_current_version, list_migrations

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = ROOT / "migrations"

EXPECTED_TABLE_NAMES = {
    "league_mappings",
    "events",
    "snapshots",
    "reference_odds",
    "model_versions",
    "model_probabilities",
    "manual_odds",
    "bets",
    "decision_explanation",
    "decision_logs",
    "scheduled_closures",
    "closing_odds",
    "clv_records",
    "bankroll_history",
    "audit_log",
    "performance_snapshots",
    "model_artifacts",
    "active_models",
    "rate_limit_budget",
    "team_aliases",
    "data_quality_logs",
    "validation_counter",
    "historical_imports",
    "historical_results",
}

# Inventario por NOMBRES (no por cardinalidad hardcodeada): cada índice explícito
# creado por las migraciones, verificado contra una BD recién migrada.
EXPECTED_INDEX_NAMES = {
    "bets_status_idx",
    "idx_data_quality_logs_created_at",
    "idx_data_quality_logs_entity",
    "idx_data_quality_logs_reason_code",
    "idx_hi_competition_season",
    "idx_hr_lookup",
    "idx_hr_season",
    "idx_hr_teams",
    "idx_snapshots_event_captured",
    "idx_snapshots_status",
    "idx_team_aliases_canonical",
    "idx_team_aliases_lookup",
    "idx_team_aliases_status",
    "index_decision_logs_competition_code_reason_code_created_at_utc",
    "index_events_kickoff_utc",
    "index_events_match_status",
    "index_scheduled_closures_status_scheduled_for_utc",
}


def _table_names(conn: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def _index_names(conn: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='index' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def test_bd_vacia_migra_de_0_a_ultima_version(tmp_path):
    conn = get_connection(tmp_path / "vacia.db")
    try:
        migrations = list_migrations(MIGRATIONS_DIR)
        versions = [version for version, _ in migrations]
        expected_names = [path.name for _, path in migrations]

        assert versions == sorted(versions)
        assert get_current_version(conn) == 0

        applied = apply_migrations(conn, MIGRATIONS_DIR)

        assert applied == expected_names
        assert get_current_version(conn) == versions[-1]
        assert set(_table_names(conn)) == EXPECTED_TABLE_NAMES
        assert set(_index_names(conn)) == EXPECTED_INDEX_NAMES
    finally:
        conn.close()


def test_aplicar_dos_veces_no_rompe_ni_duplica(tmp_path):
    conn = get_connection(tmp_path / "doble.db")
    try:
        first = apply_migrations(conn, MIGRATIONS_DIR)
        second = apply_migrations(conn, MIGRATIONS_DIR)

        assert len(first) == len(list_migrations(MIGRATIONS_DIR))
        assert second == []
        assert get_current_version(conn) == list_migrations(MIGRATIONS_DIR)[-1][0]
        assert set(_table_names(conn)) == EXPECTED_TABLE_NAMES
        assert set(_index_names(conn)) == EXPECTED_INDEX_NAMES
        assert len(_index_names(conn)) == len(set(_index_names(conn)))
    finally:
        conn.close()


def test_migracion_invalida_hace_rollback_y_deja_version_intacta(tmp_path):
    migrations_dir = tmp_path / "migrations_fallo"
    migrations_dir.mkdir()
    (migrations_dir / "0002_bad.sql").write_text(
        "CREATE TABLE tabla_parcial(x);\nESTO NO ES SQL;\n",
        encoding="utf-8",
    )

    conn = get_connection(tmp_path / "fallo.db")
    try:
        conn.execute("PRAGMA user_version = 1")
        conn.commit()

        with pytest.raises(RuntimeError, match="0002_bad.sql"):
            apply_migrations(conn, migrations_dir)

        assert get_current_version(conn) == 1
        assert "tabla_parcial" not in _table_names(conn)
    finally:
        conn.close()


def test_migracion_invalida_desde_cero_deja_version_cero(tmp_path):
    migrations_dir = tmp_path / "migrations_cero"
    migrations_dir.mkdir()
    (migrations_dir / "0001_bad.sql").write_text(
        "ESTO NO ES SQL;\n",
        encoding="utf-8",
    )

    conn = get_connection(tmp_path / "cero.db")
    try:
        with pytest.raises(RuntimeError, match="0001_bad.sql"):
            apply_migrations(conn, migrations_dir)

        assert get_current_version(conn) == 0
    finally:
        conn.close()


def test_get_connection_activa_pragmas(tmp_path):
    conn = get_connection(tmp_path / "pragmas.db")
    try:
        assert conn.row_factory is sqlite3.Row
        assert (
            conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        )
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        conn.close()


def test_checks_de_bets_rechazan_valores_invalidos(tmp_path):
    conn = get_connection(tmp_path / "checks.db")
    try:
        apply_migrations(conn, MIGRATIONS_DIR)
        conn.execute(
            "INSERT INTO events "
            "(event_id, competition_code, home_team, away_team, kickoff_utc, "
            "match_status, created_at_utc, updated_at_utc) "
            "VALUES ('event-1', 'SP1', 'Home', 'Away', '2026-01-01T00:00:00Z', "
            "'scheduled', '2025-01-01T00:00:00Z', '2025-01-01T00:00:00Z')"
        )
        invalid_values = [
            ("manual_odds", 0.5),
            ("stake", -10),
            ("model_probability", 7.5),
        ]
        for index, (field, value) in enumerate(invalid_values):
            values = {
                "manual_odds": 2.0,
                "stake": 10.0,
                "model_probability": 0.5,
            }
            values[field] = value
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO bets "
                    "(event_id, market, selection, manual_odds, stake, ev, "
                    "model_probability, status, idempotency_key, created_at_utc) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "event-1",
                        "1x2",
                        "home",
                        values["manual_odds"],
                        values["stake"],
                        0.1,
                        values["model_probability"],
                        "open",
                        f"invalid-{index}",
                        "2025-01-01T00:00:00Z",
                    ),
                )
    finally:
        conn.close()


def test_begin_immediate_precede_lectura_user_version():
    source = inspect.getsource(apply_migrations)
    assert source.index('conn.execute("BEGIN IMMEDIATE")') < source.index(
        "get_current_version(conn)"
    )


def test_migracion_acepta_comentario_inline(tmp_path):
    migrations_dir = tmp_path / "migrations_comentarios"
    migrations_dir.mkdir()
    (migrations_dir / "0001_comments.sql").write_text(
        "CREATE TABLE comment_test(value INTEGER); -- comentario inline\n"
        "INSERT INTO comment_test(value) VALUES (7); -- comentario final\n",
        encoding="utf-8",
    )

    conn = get_connection(tmp_path / "comments.db")
    try:
        assert apply_migrations(conn, migrations_dir) == ["0001_comments.sql"]
        assert conn.execute("SELECT value FROM comment_test").fetchone()[0] == 7
    finally:
        conn.close()


def _create_v4_migrations_dir(parent: Path) -> Path:
    migrations_dir = parent / "migrations_v4"
    migrations_dir.mkdir()
    for version in range(1, 5):
        source = next(MIGRATIONS_DIR.glob(f"{version:04d}_*.sql"))
        shutil.copy2(source, migrations_dir / source.name)
    return migrations_dir


def _insert_valid_bet(conn: sqlite3.Connection, event_id: str, key: str) -> None:
    conn.execute(
        "INSERT INTO events "
        "(event_id, competition_code, home_team, away_team, kickoff_utc, "
        "match_status, created_at_utc, updated_at_utc) "
        "VALUES (?, 'SP1', 'Home', 'Away', '2026-01-01T00:00:00Z', "
        "'scheduled', '2025-01-01T00:00:00Z', '2025-01-01T00:00:00Z')",
        (event_id,),
    )
    conn.execute(
        "INSERT INTO bets "
        "(event_id, market, selection, manual_odds, stake, ev, "
        "model_probability, status, idempotency_key, created_at_utc) "
        "VALUES (?, '1x2', 'home', 2.0, 10.0, 0.1, 0.5, 'open', ?, ?)",
        (event_id, key, "2025-01-01T00:00:00Z"),
    )


def test_0005_upgrade_desde_v4_rechaza_datos_invalidos(tmp_path):
    v4_dir = _create_v4_migrations_dir(tmp_path)
    conn = get_connection(tmp_path / "v4.db")
    try:
        apply_migrations(conn, v4_dir)
        assert get_current_version(conn) == 4
        _insert_valid_bet(conn, "event-v4", "valid-v4")
        conn.commit()

        migration_5_dir = tmp_path / "migration_5"
        migration_5_dir.mkdir()
        migration_5 = next(MIGRATIONS_DIR.glob("0005_*.sql"))
        shutil.copy2(migration_5, migration_5_dir / migration_5.name)
        assert apply_migrations(conn, migration_5_dir) == [migration_5.name]
        assert get_current_version(conn) == 5
        assert conn.execute("SELECT count(*) FROM bets").fetchone()[0] == 1

        invalid_values = [
            ("manual_odds", 0.5),
            ("stake", -5),
            ("model_probability", 1.4),
            ("manual_odds", "texto"),
        ]
        for index, (field, value) in enumerate(invalid_values):
            values = {
                "manual_odds": 2.0,
                "stake": 10.0,
                "model_probability": 0.5,
            }
            values[field] = value
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO bets "
                    "(event_id, market, selection, manual_odds, stake, ev, "
                    "model_probability, status, idempotency_key, created_at_utc) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "event-v4",
                        "1x2",
                        "home",
                        values["manual_odds"],
                        values["stake"],
                        0.1,
                        values["model_probability"],
                        "open",
                        f"invalid-v4-{index}",
                        "2025-01-01T00:00:00Z",
                    ),
                )
    finally:
        conn.close()


def test_0005_nueva_igual_a_migrada(tmp_path):
    fresh = get_connection(tmp_path / "fresh.db")
    migrated = get_connection(tmp_path / "migrated.db")
    try:
        apply_migrations(fresh, MIGRATIONS_DIR)
        v4_dir = _create_v4_migrations_dir(tmp_path)
        apply_migrations(migrated, v4_dir)
        apply_migrations(migrated, MIGRATIONS_DIR)

        fresh_ddl = fresh.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='bets'"
        ).fetchone()[0]
        migrated_ddl = migrated.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='bets'"
        ).fetchone()[0]
        assert fresh_ddl == migrated_ddl

        fresh_columns = [
            tuple(row) for row in fresh.execute("PRAGMA table_info(bets)")
        ]
        migrated_columns = [
            tuple(row) for row in migrated.execute("PRAGMA table_info(bets)")
        ]
        assert fresh_columns == migrated_columns
    finally:
        fresh.close()
        migrated.close()


def test_comentario_dentro_de_string_no_corta(tmp_path):
    migrations_dir = tmp_path / "migrations_string_comment"
    migrations_dir.mkdir()
    (migrations_dir / "0001_team.sql").write_text(
        "CREATE TABLE teams(name TEXT);\n"
        "INSERT INTO teams(name) VALUES ('Team -- A');\n",
        encoding="utf-8",
    )

    conn = get_connection(tmp_path / "team.db")
    try:
        apply_migrations(conn, migrations_dir)
        assert conn.execute("SELECT name FROM teams").fetchone()[0] == "Team -- A"
    finally:
        conn.close()


def test_0005_con_filas_hijas(tmp_path):
    v4_dir = _create_v4_migrations_dir(tmp_path)
    conn = get_connection(tmp_path / "v4_children.db")
    try:
        apply_migrations(conn, v4_dir)
        _insert_valid_bet(conn, "event-child", "bet-child")
        bet_id = conn.execute(
            "SELECT bet_id FROM bets WHERE idempotency_key = 'bet-child'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO model_versions "
            "(competition_code, train_until_utc, matches_count, hyperparams_json, "
            "created_at_utc) VALUES ('SP1', '2025-12-31T23:59:59Z', 10, '{}', "
            "'2026-01-01T00:00:00Z')"
        )
        model_version_id = conn.execute(
            "SELECT model_version_id FROM model_versions WHERE competition_code='SP1'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO scheduled_closures (bet_id, scheduled_for_utc, status) "
            "VALUES (?, '2026-01-01T00:00:00Z', 'pending')",
            (bet_id,),
        )
        conn.execute(
            "INSERT INTO closing_odds "
            "(bet_id, closing_odds, source, fallback_reason, captured_at_utc) "
            "VALUES (?, 2.1, 'book', NULL, '2026-01-01T00:00:00Z')",
            (bet_id,),
        )
        conn.execute(
            "INSERT INTO clv_records "
            "(bet_id, clv_pct, entry_implied_prob, closing_fair_prob, "
            "beat_closing_line, calculated_at_utc) "
            "VALUES (?, 0.1, 0.5, 0.45, 1, '2026-01-01T00:00:00Z')",
            (bet_id,),
        )
        conn.execute(
            "INSERT INTO bankroll_history "
            "(amount_delta, balance_after, reason, bet_id, created_at_utc) "
            "VALUES (-10, 90, 'bet placed', ?, '2026-01-01T00:00:00Z')",
            (bet_id,),
        )
        conn.execute(
            "INSERT INTO decision_explanation "
            "(bet_id, model_version_id, decision_rules_version, devig_method, "
            "model_probability, implied_probability, ev, edge_pct, decision, "
            "reasons_json) VALUES (?, ?, 'v1', 'multiplicative', 0.5, 0.48, "
            "0.1, 0.02, 'bet', '[]')",
            (bet_id, model_version_id),
        )
        conn.commit()
        bet_before = tuple(
            conn.execute("SELECT * FROM bets WHERE bet_id = ?", (bet_id,)).fetchone()
        )

        applied = apply_migrations(conn, MIGRATIONS_DIR)

        assert "0005_bets_constraints.sql" in applied
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert tuple(
            conn.execute("SELECT * FROM bets WHERE bet_id = ?", (bet_id,)).fetchone()
        ) == bet_before
        for table in (
            "scheduled_closures",
            "closing_odds",
            "clv_records",
            "bankroll_history",
            "decision_explanation",
        ):
            row = conn.execute(
                f"SELECT bet_id FROM {table} WHERE bet_id = ?", (bet_id,)
            ).fetchone()
            assert row is not None
            assert row[0] == bet_id
    finally:
        conn.close()


def test_0005_preserva_secuencia_al_borrar_maximo(tmp_path):
    v4_dir = _create_v4_migrations_dir(tmp_path)
    conn = get_connection(tmp_path / "v4_sequence_max.db")
    try:
        apply_migrations(conn, v4_dir)
        for index in range(1, 4):
            _insert_valid_bet(conn, f"event-seq-{index}", f"bet-seq-{index}")
        conn.execute("DELETE FROM bets WHERE bet_id = 3")
        conn.commit()

        apply_migrations(conn, MIGRATIONS_DIR)
        _insert_valid_bet(conn, "event-seq-4", "bet-seq-4")
        _insert_valid_bet(conn, "event-seq-5", "bet-seq-5")
        assert conn.execute(
            "SELECT bet_id FROM bets WHERE idempotency_key = 'bet-seq-4'"
        ).fetchone()[0] == 4
        assert conn.execute(
            "SELECT bet_id FROM bets WHERE idempotency_key = 'bet-seq-5'"
        ).fetchone()[0] == 5
    finally:
        conn.close()


def test_0005_preserva_secuencia_al_borrar_todos(tmp_path):
    v4_dir = _create_v4_migrations_dir(tmp_path)
    conn = get_connection(tmp_path / "v4_sequence_all_deleted.db")
    try:
        apply_migrations(conn, v4_dir)
        for index in range(1, 4):
            _insert_valid_bet(conn, f"event-all-{index}", f"bet-all-{index}")
        conn.execute("DELETE FROM bets")
        conn.commit()

        apply_migrations(conn, MIGRATIONS_DIR)
        _insert_valid_bet(conn, "event-all-4", "bet-all-4")
        assert conn.execute(
            "SELECT bet_id FROM bets WHERE idempotency_key = 'bet-all-4'"
        ).fetchone()[0] == 4
    finally:
        conn.close()


def test_0005_tabla_vacia_sin_secuencia_previa(tmp_path):
    v4_dir = _create_v4_migrations_dir(tmp_path)
    conn = get_connection(tmp_path / "v4_sequence_empty.db")
    try:
        apply_migrations(conn, v4_dir)
        assert conn.execute(
            "SELECT count(*) FROM sqlite_sequence WHERE name = 'bets'"
        ).fetchone()[0] == 0

        apply_migrations(conn, MIGRATIONS_DIR)
        _insert_valid_bet(conn, "event-empty-1", "bet-empty-1")
        assert conn.execute(
            "SELECT bet_id FROM bets WHERE idempotency_key = 'bet-empty-1'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_0005_conserva_secuencia_sin_borrados(tmp_path):
    v4_dir = _create_v4_migrations_dir(tmp_path)
    conn = get_connection(tmp_path / "v4_sequence_no_deletes.db")
    try:
        apply_migrations(conn, v4_dir)
        for index in range(1, 4):
            _insert_valid_bet(conn, f"event-intact-{index}", f"bet-intact-{index}")
        conn.commit()

        apply_migrations(conn, MIGRATIONS_DIR)
        _insert_valid_bet(conn, "event-intact-4", "bet-intact-4")
        assert conn.execute(
            "SELECT bet_id FROM bets WHERE idempotency_key = 'bet-intact-4'"
        ).fetchone()[0] == 4
    finally:
        conn.close()


def test_0005_rollback_si_fk_check_falla(tmp_path):
    v4_dir = _create_v4_migrations_dir(tmp_path)
    conn = get_connection(tmp_path / "v4_fk_failure.db")
    try:
        apply_migrations(conn, v4_dir)
        bad_migrations = tmp_path / "bad_migrations"
        bad_migrations.mkdir()
        (bad_migrations / "0005_orphan.sql").write_text(
            "INSERT INTO scheduled_closures "
            "(bet_id, scheduled_for_utc, status) "
            "VALUES (999999, '2026-01-01T00:00:00Z', 'pending');\n",
            encoding="utf-8",
        )

        with pytest.raises(RuntimeError, match="foreign key violations"):
            apply_migrations(conn, bad_migrations)

        assert get_current_version(conn) == 4
        assert conn.execute("SELECT count(*) FROM scheduled_closures").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_0007_recrea_snapshots_con_skip_reasons_extendidos(tmp_path):
    v6_dir = tmp_path / "migrations_v6"
    v6_dir.mkdir()
    for version, path in list_migrations(MIGRATIONS_DIR):
        if version <= 6:
            shutil.copy2(path, v6_dir / path.name)

    conn = get_connection(tmp_path / "v6_snapshots.db")
    try:
        apply_migrations(conn, v6_dir)
        conn.execute(
            "INSERT INTO events (event_id, competition_code, home_team, away_team, "
            "kickoff_utc, match_status, created_at_utc, updated_at_utc) "
            "VALUES ('event-0007', 'SP1', 'Home', 'Away', '2030-01-01T12:00:00+00:00', "
            "'scheduled', '2029-12-01T00:00:00+00:00', '2029-12-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO snapshots "
            "(event_id, market, selection, odds, source, status, skip_reason, captured_at_utc) "
            "VALUES ('event-0007', '1X2', 'HOME', 0, 'system', 'skipped', "
            "'daily_cap_reached', '2029-12-31T12:00:00+00:00')"
        )
        conn.commit()

        applied = apply_migrations(conn, MIGRATIONS_DIR)
        assert "0007_extend_snapshot_skip_reasons.sql" in applied
        expected_final = max(v for v, _ in list_migrations(MIGRATIONS_DIR))
        assert get_current_version(conn) == expected_final
        row = conn.execute(
            "SELECT event_id, market, selection, odds, source, status, skip_reason, "
            "captured_at_utc FROM snapshots"
        ).fetchone()
        assert tuple(row) == (
            "event-0007",
            "1X2",
            "HOME",
            0.0,
            "system",
            "skipped",
            "daily_cap_reached",
            "2029-12-31T12:00:00+00:00",
        )
        accepted_reasons = (
            "daily_cap_reached",
            "too_far_from_kickoff",
            "budget_exhausted",
            "no_odds_available",
            "league_not_in_response",
            "api_error",
            "dry_run_disabled",
            "team_not_confirmed",
        )
        for index, reason in enumerate(accepted_reasons[1:], start=1):
            conn.execute(
                "INSERT INTO snapshots "
                "(event_id, market, selection, odds, source, status, skip_reason, captured_at_utc) "
                "VALUES ('event-0007', '1X2', 'HOME', 0, 'system', 'skipped', ?, ?)",
                (reason, f"2029-12-31T12:0{index}:00+00:00"),
            )
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE event_id = 'event-0007' "
            "AND status = 'skipped' AND skip_reason IS NOT NULL"
        ).fetchone()[0] == len(accepted_reasons)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO snapshots "
                "(event_id, market, selection, odds, source, status, skip_reason, captured_at_utc) "
                "VALUES ('event-0007', '1X2', 'HOME', 0, 'system', 'skipped', "
                "'foo', '2029-12-31T12:09:00+00:00')"
            )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        index_names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='snapshots'"
            )
        }
        assert {"idx_snapshots_event_captured", "idx_snapshots_status"}.issubset(index_names)
    finally:
        conn.close()


def test_0008_crea_team_aliases(tmp_path):
    conn = get_connection(tmp_path / "team_aliases.db")
    try:
        apply_migrations(conn, MIGRATIONS_DIR)

        table = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'team_aliases'"
        ).fetchone()
        assert table is not None
        index_names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'team_aliases'"
            )
        }
        assert {
            "idx_team_aliases_canonical",
            "idx_team_aliases_lookup",
            "idx_team_aliases_status",
        }.issubset(index_names)

        values = (
            "Test FC",
            "test raw",
            "E0",
            "manual",
            "pending",
            "2026-01-01T00:00:00+00:00",
        )
        conn.execute(
            "INSERT INTO team_aliases "
            "(canonical_name, raw_name, competition_code, source, status, created_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            values,
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO team_aliases "
                "(canonical_name, raw_name, competition_code, source, status, created_at_utc) "
                "VALUES ('Other', 'test raw', 'E0', 'manual', 'pending', "
                "'2026-01-01T00:00:00+00:00')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO team_aliases "
                "(canonical_name, raw_name, competition_code, source, status, created_at_utc) "
                "VALUES ('Bad source', 'bad-source', 'E0', 'unknown', 'pending', "
                "'2026-01-01T00:00:00+00:00')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO team_aliases "
                "(canonical_name, raw_name, competition_code, source, status, created_at_utc) "
                "VALUES ('Bad status', 'bad-status', 'E0', 'manual', 'unknown', "
                "'2026-01-01T00:00:00+00:00')"
            )
    finally:
        conn.close()


def test_0008_confirmed_requiere_verified_at(tmp_path):
    conn = get_connection(tmp_path / "confirmed_alias.db")
    try:
        apply_migrations(conn, MIGRATIONS_DIR)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO team_aliases "
                "(canonical_name, raw_name, competition_code, source, status, "
                "created_at_utc, verified_at_utc) "
                "VALUES ('Example FC', 'example', 'E0', 'manual', 'confirmed', "
                "'2026-01-01T00:00:00+00:00', NULL)"
            )
    finally:
        conn.close()


def test_0008_fuzzy_score_solo_en_no_manual(tmp_path):
    conn = get_connection(tmp_path / "fuzzy_score.db")
    try:
        apply_migrations(conn, MIGRATIONS_DIR)
        timestamp = "2026-01-01T00:00:00+00:00"

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO team_aliases "
                "(canonical_name, raw_name, competition_code, source, status, "
                "fuzzy_score, created_at_utc) "
                "VALUES ('Manual score', 'manual-score', 'E0', 'manual', 'pending', "
                "95, ?)" ,
                (timestamp,),
            )
        conn.execute(
            "INSERT INTO team_aliases "
            "(canonical_name, raw_name, competition_code, source, status, "
            "fuzzy_score, created_at_utc) "
            "VALUES ('Manual no score', 'manual-no-score', 'E0', 'manual', 'pending', "
            "NULL, ?)",
            (timestamp,),
        )
        conn.execute(
            "INSERT INTO team_aliases "
            "(canonical_name, raw_name, competition_code, source, status, "
            "fuzzy_score, created_at_utc) "
            "VALUES ('Pending fuzzy', 'pending-fuzzy', 'E0', 'the_odds_api', 'pending', "
            "95, ?)",
            (timestamp,),
        )
        conn.execute(
            "INSERT INTO team_aliases "
            "(canonical_name, raw_name, competition_code, source, status, fuzzy_score, "
            "created_at_utc, verified_at_utc) "
            "VALUES ('Confirmed fuzzy', 'confirmed-fuzzy', 'E0', 'the_odds_api', "
            "'confirmed', 95, ?, ?)",
            (timestamp, timestamp),
        )
        for score in (0, -1):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO team_aliases "
                    "(canonical_name, raw_name, competition_code, source, status, "
                    "fuzzy_score, created_at_utc) "
                    "VALUES ('Invalid score', ?, 'E0', 'the_odds_api', 'pending', ?, ?)",
                    (f"invalid-{score}", score, timestamp),
                )
    finally:
        conn.close()


def test_0009_team_not_confirmed_aceptado(tmp_path):
    conn = get_connection(tmp_path / "skip_team_not_confirmed.db")
    try:
        apply_migrations(conn, MIGRATIONS_DIR)
        conn.execute(
            "INSERT INTO events "
            "(event_id, competition_code, home_team, away_team, kickoff_utc, "
            "match_status, created_at_utc, updated_at_utc) "
            "VALUES ('event-0009', 'E0', 'Home', 'Away', '2030-01-01T12:00:00+00:00', "
            "'scheduled', '2029-12-01T00:00:00+00:00', '2029-12-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO snapshots "
            "(event_id, market, selection, odds, source, status, skip_reason, captured_at_utc) "
            "VALUES ('event-0009', '1X2', 'HOME', 0, 'system', 'gap', "
            "'team_not_confirmed', '2029-12-31T12:00:00+00:00')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO snapshots "
                "(event_id, market, selection, odds, source, status, skip_reason, captured_at_utc) "
                "VALUES ('event-0009', '1X2', 'HOME', 0, 'system', 'gap', "
                "'foo', '2029-12-31T12:01:00+00:00')"
            )
    finally:
        conn.close()


def test_0009_preserva_datos_existentes(tmp_path):
    v8_dir = tmp_path / "migrations_v8"
    v8_dir.mkdir()
    for version, path in list_migrations(MIGRATIONS_DIR):
        if version <= 8:
            shutil.copy2(path, v8_dir / path.name)

    conn = get_connection(tmp_path / "preserve_v8_snapshots.db")
    try:
        apply_migrations(conn, v8_dir)
        conn.execute(
            "INSERT INTO events "
            "(event_id, competition_code, home_team, away_team, kickoff_utc, "
            "match_status, created_at_utc, updated_at_utc) "
            "VALUES ('event-preserve-0009', 'SP1', 'Manchester United', 'Arsenal', "
            "'2030-01-01T12:00:00+00:00', 'scheduled', "
            "'2029-12-01T00:00:00+00:00', '2029-12-01T00:00:00+00:00')"
        )
        snapshot_id = conn.execute(
            "INSERT INTO snapshots "
            "(event_id, market, selection, odds, source, status, skip_reason, captured_at_utc) "
            "VALUES ('event-preserve-0009', '1X2', 'HOME', 2.0, 'pinnacle', 'valid', "
            "NULL, '2029-12-31T12:00:00+00:00')"
        ).lastrowid
        model_version_id = conn.execute(
            "INSERT INTO model_versions "
            "(competition_code, train_until_utc, matches_count, hyperparams_json, created_at_utc) "
            "VALUES ('SP1', '2029-12-01T00:00:00+00:00', 10, '{}', "
            "'2029-12-01T00:00:00+00:00')"
        ).lastrowid
        bet_id = conn.execute(
            "INSERT INTO bets "
            "(event_id, market, selection, manual_odds, stake, ev, model_probability, "
            "status, idempotency_key, created_at_utc) "
            "VALUES ('event-preserve-0009', '1X2', 'HOME', 2.0, 10.0, 0.05, 0.55, "
            "'open', 'test-key-0009', '2029-12-31T12:00:00+00:00')"
        ).lastrowid
        conn.execute(
            "INSERT INTO decision_explanation "
            "(bet_id, model_version_id, decision_rules_version, sharp_odds_used, "
            "sharp_source, snapshot_id_used, devig_method, model_probability, "
            "implied_probability, ev, edge_pct, decision, reasons_json) "
            "VALUES (?, ?, 'v1', 2.0, 'pinnacle', ?, 'multiplicative', "
            "0.55, 0.5, 0.05, 5.0, 'bet', '{}')",
            (bet_id, model_version_id, snapshot_id),
        )
        conn.commit()
        before = conn.execute(
            "SELECT snapshot_id, event_id, market, selection, odds, source, status, "
            "skip_reason, captured_at_utc FROM snapshots ORDER BY snapshot_id"
        ).fetchall()

        applied = apply_migrations(conn, MIGRATIONS_DIR)

        assert "0009_snapshot_skip_team_not_confirmed.sql" in applied
        expected_final = max(v for v, _ in list_migrations(MIGRATIONS_DIR))
        assert get_current_version(conn) == expected_final
        after = conn.execute(
            "SELECT snapshot_id, event_id, market, selection, odds, source, status, "
            "skip_reason, captured_at_utc FROM snapshots ORDER BY snapshot_id"
        ).fetchall()
        assert [tuple(row) for row in after] == [tuple(row) for row in before]
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE event_id = ?",
            ("event-preserve-0009",),
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT snapshot_id_used FROM decision_explanation WHERE bet_id = ?",
            (bet_id,),
        ).fetchone()[0] == snapshot_id
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


def test_0010_preserva_decision_explanation_fk(tmp_path):
    migration_name = "0010_data_quality_logs.sql"
    migrations = list_migrations(MIGRATIONS_DIR)
    migration_version = next(v for v, path in migrations if path.name == migration_name)
    prior_migrations_dir = tmp_path / "migrations_before_data_quality"
    prior_migrations_dir.mkdir()
    for version, path in migrations:
        if version < migration_version:
            shutil.copy2(path, prior_migrations_dir / path.name)

    conn = get_connection(tmp_path / "data_quality_migration.db")
    try:
        apply_migrations(conn, prior_migrations_dir)
        conn.execute(
            "INSERT INTO events (event_id, competition_code, home_team, away_team, "
            "kickoff_utc, match_status, created_at_utc, updated_at_utc) "
            "VALUES ('event-0010', 'SP1', 'Home', 'Away', '2030-01-01T12:00:00Z', "
            "'scheduled', '2029-12-01T00:00:00Z', '2029-12-01T00:00:00Z')"
        )
        snapshot_id = conn.execute(
            "INSERT INTO snapshots (event_id, market, selection, odds, source, status, "
            "skip_reason, captured_at_utc) VALUES ('event-0010', '1X2', 'HOME', 2.1, "
            "'pinnacle', 'valid', NULL, '2029-12-31T12:00:00Z')"
        ).lastrowid
        model_version_id = conn.execute(
            "INSERT INTO model_versions (competition_code, train_until_utc, matches_count, "
            "hyperparams_json, created_at_utc) VALUES ('SP1', '2029-12-01T00:00:00Z', "
            "10, '{}', '2029-12-01T00:00:00Z')"
        ).lastrowid
        bet_id = conn.execute(
            "INSERT INTO bets (event_id, market, selection, manual_odds, stake, ev, "
            "model_probability, status, idempotency_key, created_at_utc) "
            "VALUES ('event-0010', '1X2', 'HOME', 2.0, 10.0, 0.05, 0.55, "
            "'open', 'test-key-0010', '2029-12-31T12:00:00Z')"
        ).lastrowid
        conn.execute(
            "INSERT INTO decision_explanation (bet_id, model_version_id, "
            "decision_rules_version, sharp_odds_used, sharp_source, snapshot_id_used, "
            "devig_method, model_probability, implied_probability, ev, edge_pct, "
            "decision, reasons_json) VALUES (?, ?, 'v1', 2.1, 'pinnacle', ?, "
            "'multiplicative', 0.55, 0.5, 0.05, 5.0, 'bet', '{}')",
            (bet_id, model_version_id, snapshot_id),
        )
        conn.commit()
        before = [tuple(row) for row in conn.execute("SELECT * FROM snapshots")]

        shutil.copy2(MIGRATIONS_DIR / migration_name, prior_migrations_dir)
        applied = apply_migrations(conn, prior_migrations_dir)

        assert applied == [migration_name]
        expected_final = max(v for v, _ in list_migrations(prior_migrations_dir))
        assert get_current_version(conn) == expected_final
        assert [tuple(row) for row in conn.execute("SELECT * FROM snapshots")] == before
        assert conn.execute(
            "SELECT snapshot_id_used FROM decision_explanation WHERE bet_id = ?",
            (bet_id,),
        ).fetchone()[0] == snapshot_id
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.execute(
            "INSERT INTO snapshots (event_id, market, selection, odds, source, status, "
            "skip_reason, captured_at_utc) VALUES ('event-0010', '1X2', 'ALL', 0, "
            "'system', 'gap', 'stale_data', '2030-01-01T12:01:00Z')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO snapshots (event_id, market, selection, odds, source, status, "
                "skip_reason, captured_at_utc) VALUES ('event-0010', '1X2', 'ALL', 0, "
                "'system', 'gap', 'unknown_reason', '2030-01-01T12:02:00Z')"
            )
        conn.execute(
            "INSERT INTO data_quality_logs (entity_type, entity_id, reason_code, message, "
            "created_at_utc) VALUES ('odds', 'event-0010', 'stale_data', 'old odds', "
            "'2030-01-01T12:00:00Z')"
        )
        assert conn.execute("SELECT count(*) FROM data_quality_logs").fetchone()[0] == 1
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND tbl_name='data_quality_logs'"
            )
        }
        assert {
            "idx_data_quality_logs_created_at",
            "idx_data_quality_logs_reason_code",
            "idx_data_quality_logs_entity",
        }.issubset(indexes)
        assert {
            "idx_snapshots_event_captured",
            "idx_snapshots_status",
        }.issubset(
            {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='snapshots'"
                )
            }
        )
    finally:
        conn.close()


def _insert_historical_result(conn: sqlite3.Connection, **overrides):
    row = {
        "competition_code": "SP1",
        "season": "2122",
        "match_date_utc": "2022-08-13T00:00:00+00:00",
        "home_team": "Real Madrid",
        "away_team": "Celta Vigo",
        "home_goals": 2,
        "away_goals": 1,
        "result": "H",
        "odds_open_home": 1.30,
        "odds_open_draw": 5.50,
        "odds_open_away": 8.50,
        "odds_close_home": 1.25,
        "odds_close_draw": 5.80,
        "odds_close_away": 9.50,
        "odds_open_available_at_utc": "2022-08-13T00:00:00+00:00",
        "odds_close_available_at_utc": "2022-08-13T00:00:00+00:00",
        "closing_source": "pinnacle",
        "source_file": "SP1_2122.csv",
        "imported_at_utc": "2026-11-28T00:00:00+00:00",
    }
    row.update(overrides)
    conn.execute(
        "INSERT INTO historical_results ("
        " competition_code, season, match_date_utc, home_team, away_team,"
        " home_goals, away_goals, result,"
        " odds_open_home, odds_open_draw, odds_open_away,"
        " odds_close_home, odds_close_draw, odds_close_away,"
        " odds_open_available_at_utc, odds_close_available_at_utc,"
        " closing_source, source_file, imported_at_utc"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        tuple(row.values()),
    )


def test_0012_crea_tablas_historicas(tmp_path):
    conn = get_connection(tmp_path / "historico.db")
    try:
        apply_migrations(conn, MIGRATIONS_DIR)
        tables = set(_table_names(conn))
        assert {"historical_imports", "historical_results"}.issubset(tables)

        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master"
                " WHERE type='index'"
                " AND tbl_name IN ('historical_imports', 'historical_results')"
            )
        }
        assert {
            "idx_hi_competition_season",
            "idx_hr_lookup",
            "idx_hr_teams",
            "idx_hr_season",
        }.issubset(indexes)

        with pytest.raises(sqlite3.IntegrityError):
            _insert_historical_result(conn, odds_open_home=0.5)
        with pytest.raises(sqlite3.IntegrityError):
            _insert_historical_result(
                conn,
                competition_code="E0",
                home_team="Liverpool",
                closing_source="betfair",
            )
        version = max(v for v, _ in list_migrations(MIGRATIONS_DIR))
        assert get_current_version(conn) == version
    finally:
        conn.close()


def test_0012_rechaza_goles_negativos(tmp_path):
    conn = get_connection(tmp_path / "goles_negativos.db")
    try:
        apply_migrations(conn, MIGRATIONS_DIR)
        with pytest.raises(sqlite3.IntegrityError):
            _insert_historical_result(conn, home_goals=-1)
        with pytest.raises(sqlite3.IntegrityError):
            _insert_historical_result(conn, away_goals=-1)
    finally:
        conn.close()


def test_0012_rechaza_result_invalido(tmp_path):
    conn = get_connection(tmp_path / "resultado_invalido.db")
    try:
        apply_migrations(conn, MIGRATIONS_DIR)
        with pytest.raises(sqlite3.IntegrityError):
            _insert_historical_result(conn, result="X")
    finally:
        conn.close()


def test_0012_unique_por_partido(tmp_path):
    conn = get_connection(tmp_path / "partido_unico.db")
    try:
        apply_migrations(conn, MIGRATIONS_DIR)
        _insert_historical_result(conn)
        with pytest.raises(sqlite3.IntegrityError):
            _insert_historical_result(conn)
        count = conn.execute(
            "SELECT COUNT(*) FROM historical_results"
        ).fetchone()[0]
        assert count == 1
    finally:
        conn.close()
