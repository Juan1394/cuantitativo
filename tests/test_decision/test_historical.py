"""Tests de la ingesta histórica desde football-data.co.uk.

Las descargas de red se simulan con pytest-httpx o monkeypatch; ningún test
pega contra football-data.co.uk de verdad.
"""

import hashlib
import shutil
from pathlib import Path

import httpx
import pytest

from src.db import get_connection
from src.decision import historical
from src.migrations import apply_migrations

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = ROOT / "migrations"
FIXTURES = ROOT / "tests" / "fixtures" / "historical"
PINNACLE_URL = "https://www.football-data.co.uk/mmz4281/2122/SP1.csv"


@pytest.fixture()
def conn(tmp_path):
    connection = get_connection(tmp_path / "historical.db")
    apply_migrations(connection, MIGRATIONS_DIR)
    yield connection
    connection.close()


def _parse_fixture(name, competition_code="SP1", season="2122"):
    return historical.parse_season_csv(
        FIXTURES / name, competition_code, season
    )


def _import_meta(name, competition_code="SP1", season="2122"):
    path = FIXTURES / name
    content = path.read_bytes()
    return {
        "file_name": f"{competition_code}_{season}.csv",
        "path": path,
        "checksum": hashlib.sha256(content).hexdigest(),
        "source_url": PINNACLE_URL,
        "rows": 3,
        "competition_code": competition_code,
        "season": season,
    }


def _fake_download(fixture_name):
    def fake_download(competition_code, season, output_dir):
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        target = output_dir / f"{competition_code}_{season}.csv"
        shutil.copy(FIXTURES / fixture_name, target)
        content = target.read_bytes()
        return {
            "file_name": target.name,
            "path": target,
            "checksum": hashlib.sha256(content).hexdigest(),
            "source_url": (
                f"https://www.football-data.co.uk/mmz4281/{season}/{competition_code}.csv"
            ),
            "rows": sum(1 for line in content.splitlines() if line.strip()) - 1,
        }

    return fake_download


def _insert_result(conn, **overrides):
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


def test_parse_season_csv_columnas_reales():
    rows = _parse_fixture("sp1_with_pinnacle.csv")
    assert len(rows) == 3
    first = rows[0]
    assert first["competition_code"] == "SP1"
    assert first["season"] == "2122"
    assert first["home_team"] == "Real Madrid"
    assert first["away_team"] == "Celta Vigo"
    assert first["home_goals"] == 2
    assert first["away_goals"] == 1
    assert first["result"] == "H"
    assert first["odds_open_home"] == pytest.approx(1.30)
    assert first["odds_open_draw"] == pytest.approx(5.50)
    assert first["odds_open_away"] == pytest.approx(8.50)
    assert first["source_file"] == "sp1_with_pinnacle.csv"


def test_parse_season_csv_sin_pinnacle_usa_bet365_fallback():
    rows = _parse_fixture("e0_without_pinnacle.csv", "E0", "2122")
    assert len(rows) == 3
    assert all(row["closing_source"] == "bet365_fallback" for row in rows)
    for row in rows:
        assert row["odds_close_home"] == row["odds_open_home"]
        assert row["odds_close_draw"] == row["odds_open_draw"]
        assert row["odds_close_away"] == row["odds_open_away"]


def test_parse_season_csv_con_pinnacle_usa_pinnacle():
    rows = _parse_fixture("sp1_with_pinnacle.csv")
    assert len(rows) == 3
    assert all(row["closing_source"] == "pinnacle" for row in rows)
    first = rows[0]
    assert first["odds_close_home"] == pytest.approx(1.25)
    assert first["odds_close_draw"] == pytest.approx(5.80)
    assert first["odds_close_away"] == pytest.approx(9.50)
    assert first["odds_open_home"] == pytest.approx(1.30)


def test_parse_season_csv_lookahead_close_es_kickoff():
    rows = _parse_fixture("sp1_with_pinnacle.csv")
    assert rows
    for row in rows:
        assert row["odds_close_available_at_utc"] == row["match_date_utc"]
        assert row["odds_open_available_at_utc"] == row["match_date_utc"]
        assert row["match_date_utc"].endswith("T00:00:00+00:00")


def test_parse_season_csv_fechas_dd_mm_yyyy():
    rows = _parse_fixture("sp1_with_pinnacle.csv")
    assert rows[0]["match_date_utc"].startswith("2021-08-13")
    assert rows[1]["match_date_utc"].startswith("2021-08-14")
    assert rows[2]["match_date_utc"].startswith("2021-08-15")


def test_import_season_inserta_y_devuelve_count(conn):
    rows = _parse_fixture("sp1_with_pinnacle.csv")
    meta = _import_meta("sp1_with_pinnacle.csv")

    inserted = historical.import_season(conn, rows, meta)

    assert inserted == 3
    assert conn.execute("SELECT COUNT(*) FROM historical_results").fetchone()[0] == 3
    import_row = conn.execute(
        "SELECT file_name, rows_imported, checksum_sha256, competition_code, season"
        " FROM historical_imports"
    ).fetchone()
    assert import_row["file_name"] == "SP1_2122.csv"
    assert import_row["rows_imported"] == 3
    assert import_row["checksum_sha256"] == meta["checksum"]
    assert import_row["competition_code"] == "SP1"
    assert import_row["season"] == "2122"


def test_import_season_idempotente(conn):
    rows = _parse_fixture("sp1_with_pinnacle.csv")
    meta = _import_meta("sp1_with_pinnacle.csv")

    first = historical.import_season(conn, rows, meta)
    second = historical.import_season(conn, rows, meta)

    assert first == 3
    assert second == 0
    assert conn.execute("SELECT COUNT(*) FROM historical_results").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 1


def test_ingest_all_normaliza_equipos(monkeypatch, conn, tmp_path):
    monkeypatch.setattr(historical, "download_season", _fake_download("e0_2122.csv"))

    result = historical.ingest_all(conn, tmp_path / "out", ["2122"])

    assert result["errors"] == []
    assert result["total_rows"] == 3
    assert {item["competition_code"] for item in result["imports"]} == {"SP1", "E0", "I1"}
    teams = {
        row[0]
        for row in conn.execute(
            "SELECT home_team FROM historical_results WHERE competition_code = 'E0'"
        )
    } | {
        row[0]
        for row in conn.execute(
            "SELECT away_team FROM historical_results WHERE competition_code = 'E0'"
        )
    }
    assert teams == {
        "Manchester United",
        "Manchester City",
        "Arsenal",
        "Liverpool",
        "Chelsea",
    }


def test_ingest_all_equipo_desconocido_inserta_pending(monkeypatch, conn, tmp_path):
    monkeypatch.setattr(
        historical, "download_season", _fake_download("e0_unknown_team.csv")
    )

    result = historical.ingest_all(conn, tmp_path / "out", ["2122"])

    assert result["errors"] == []
    pending = conn.execute(
        "SELECT raw_name, status FROM team_aliases"
        " WHERE raw_name = 'Tottenham' AND competition_code = 'E0'"
    ).fetchall()
    assert pending, "debe quedar un alias pending para el equipo desconocido"
    assert all(row["status"] == "pending" for row in pending)
    resolved = conn.execute(
        "SELECT COUNT(*) FROM historical_results WHERE competition_code = 'E0'"
    ).fetchone()[0]
    assert resolved == 2


def test_verify_lookahead_safety_ok(conn):
    rows = _parse_fixture("e0_2122.csv", "E0", "2122")
    historical.import_season(conn, rows, _import_meta("e0_2122.csv", "E0", "2122"))

    report = historical.verify_lookahead_safety(conn)

    assert report["violations_close"] == 0
    assert report["violations_open"] == 0
    assert report["sample_violations"] == []


def test_verify_lookahead_safety_detecta_violacion(conn):
    _insert_result(
        conn,
        match_date_utc="2022-08-13T00:00:00+00:00",
        odds_open_available_at_utc=None,
        odds_close_available_at_utc="2022-08-12T00:00:00+00:00",
    )

    report = historical.verify_lookahead_safety(conn)

    assert report["violations_close"] == 1
    assert report["violations_open"] == 0


def test_download_season_calcula_checksum(tmp_path, httpx_mock):
    content = (FIXTURES / "sp1_with_pinnacle.csv").read_bytes()
    httpx_mock.add_response(url=PINNACLE_URL, content=content, status_code=200)

    meta = historical.download_season("SP1", "2122", tmp_path)

    assert meta is not None
    assert meta["file_name"] == "SP1_2122.csv"
    assert (tmp_path / "SP1_2122.csv").read_bytes() == content
    assert meta["checksum"] == hashlib.sha256(content).hexdigest()
    assert meta["source_url"] == PINNACLE_URL
    assert meta["rows"] == 3


def test_download_season_error_red(tmp_path, httpx_mock):
    httpx_mock.add_exception(httpx.ConnectError("boom"))

    assert historical.download_season("SP1", "2122", tmp_path) is None


def test_verify_lookahead_safety_sample_violations(conn):
    _insert_result(
        conn,
        home_team="Real Madrid",
        away_team="Celta Vigo",
        odds_open_available_at_utc=None,
        odds_close_available_at_utc="2022-08-12T00:00:00+00:00",
    )
    _insert_result(
        conn,
        home_team="Sevilla",
        away_team="Granada",
        odds_open_available_at_utc=None,
        odds_close_available_at_utc="2022-08-13T00:00:00+00:00",
        match_date_utc="2022-08-14T00:00:00+00:00",
    )

    report = historical.verify_lookahead_safety(conn)

    assert report["violations_close"] == 2
    assert len(report["sample_violations"]) == 2
    for sample in report["sample_violations"]:
        assert "match_id" in sample
        assert "competition_code" in sample
        assert "match_date_utc" in sample


def test_valid_odds_rechaza_valores_invalidos():
    assert historical._valid_odds("abc") is None
    assert historical._valid_odds(0.5) is None
    assert historical._valid_odds(1.0) is None
    assert historical._valid_odds("") is None
    assert historical._valid_odds(2.5) == pytest.approx(2.5)


def test_parse_match_date_variantes():
    assert historical._parse_match_date(None) is None
    assert historical._parse_match_date("nan") is None
    assert historical._parse_match_date("13/08/2021") is not None
    assert historical._parse_match_date("13/08/21") is not None
    assert historical._parse_match_date("2021-08-13") is not None
    assert historical._parse_match_date("2021/08/13") is not None
    assert historical._parse_match_date("bogus") is None


def test_clean_text():
    assert historical._clean_text(None) == ""
    assert historical._clean_text(" nan ") == ""
    assert historical._clean_text("  Real Madrid ") == "Real Madrid"


def test_parse_goals():
    assert historical._parse_goals("abc") is None
    assert historical._parse_goals(-1) is None
    assert historical._parse_goals("2.0") == 2


def test_download_season_competicion_no_soportada(tmp_path):
    assert historical.download_season("XX", "2122", tmp_path) is None


def test_download_season_respuesta_vacia(tmp_path, httpx_mock):
    httpx_mock.add_response(url=PINNACLE_URL, content=b"", status_code=200)

    assert historical.download_season("SP1", "2122", tmp_path) is None


def test_parse_season_csv_fila_malformada_se_omite(tmp_path):
    csv_path = tmp_path / "malformed.csv"
    csv_path.write_text(
        "Div,Date,Time,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HTHG,HTAG,HTR,"
        "B365H,B365D,B365A\n"
        "SP1,13/08/2021,21:00,Real Madrid,Celta Vigo,,1,H,0,0,D,1.30,5.50,8.50\n"
        "SP1,14/08/2021,18:00,Sevilla,Granada,1,0,X,0,0,D,1.45,4.20,6.50\n"
        "SP1,15/08/2021,16:00,Atletico Madrid,Rayo Vallecano,1,1,D,0,0,D,1.55,3.90,5.75\n",
        encoding="utf-8",
    )

    rows = historical.parse_season_csv(csv_path, "SP1", "2122")

    assert len(rows) == 1
    assert rows[0]["home_team"] == "Atletico Madrid"


def test_parse_season_csv_odds_parciales_mejor_esfuerzo():
    rows = _parse_fixture("partial_odds.csv")
    assert len(rows) == 3

    pinnacle_row, fallback_row, empty_row = rows
    assert pinnacle_row["closing_source"] == "pinnacle"
    assert pinnacle_row["odds_close_home"] == pytest.approx(1.25)
    assert pinnacle_row["odds_close_draw"] == pytest.approx(5.80)
    assert pinnacle_row["odds_close_away"] == pytest.approx(8.50)  # cae a Bet365

    assert fallback_row["closing_source"] == "bet365_fallback"
    assert fallback_row["odds_close_home"] == pytest.approx(1.45)
    assert fallback_row["odds_close_draw"] is None
    assert fallback_row["odds_close_away"] == pytest.approx(6.50)

    assert empty_row["closing_source"] is None
    assert empty_row["odds_close_home"] is None


def test_import_season_meta_invalido(conn):
    with pytest.raises(ValueError):
        historical.import_season(conn, [], {})
    with pytest.raises(ValueError):
        historical.import_season(conn, [], {"file_name": "SP1_2122.csv"})
    with pytest.raises(ValueError):
        historical.import_season(
            conn,
            [],
            {"file_name": "SP1_2122.csv", "competition_code": "SP1", "season": "2122"},
        )


def test_import_season_hace_rollback_si_falla_una_fila(conn):
    rows = _parse_fixture("sp1_with_pinnacle.csv")
    del rows[0]["result"]  # fila malformada: provoca rollback de toda la importación
    meta = _import_meta("sp1_with_pinnacle.csv")

    with pytest.raises(KeyError):
        historical.import_season(conn, rows, meta)

    assert conn.execute("SELECT COUNT(*) FROM historical_results").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 0


def test_ingest_competitions_competicion_no_soportada(conn, tmp_path):
    result = historical.ingest_competitions(conn, tmp_path / "out", ["2122"], ("XX",))

    assert result["imports"] == []
    assert result["total_rows"] == 0
    assert result["errors"]
    assert result["errors"][0]["competition_code"] == "XX"


def test_ingest_competitions_descarga_fallida_reporta_error(
    monkeypatch, conn, tmp_path
):
    monkeypatch.setattr(historical, "download_season", lambda *args, **kwargs: None)

    result = historical.ingest_competitions(conn, tmp_path / "out", ["2122"], ("E0",))

    assert result["imports"] == []
    assert result["total_rows"] == 0
    assert len(result["errors"]) == 1
    assert result["errors"][0]["competition_code"] == "E0"
    assert result["errors"][0]["season"] == "2122"


def test_ingest_competitions_excepcion_hace_rollback(monkeypatch, conn, tmp_path):
    monkeypatch.setattr(historical, "download_season", _fake_download("e0_2122.csv"))

    def boom(*args, **kwargs):
        raise RuntimeError("parse boom")

    monkeypatch.setattr(historical, "parse_season_csv", boom)

    result = historical.ingest_competitions(conn, tmp_path / "out", ["2122"], ("E0",))

    assert result["imports"] == []
    assert len(result["errors"]) == 1
    assert "parse boom" in result["errors"][0]["error"]
