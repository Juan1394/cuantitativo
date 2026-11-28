"""Tests de integración real. Solo odds_client es mock.

Si un test falla, es un desajuste real entre módulos.
"""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from src.data_quality import get_data_health
from src.db import get_connection
from src.migrations import apply_migrations
from src.radar.normalization import get_alias_status, resolve_odds_event_to_local
from src.radar.rate_limit import RateLimitBudgetManager
from src.radar.snapshot_recorder import SnapshotRecorder
from src.radar.the_odds_api import SPORT_KEY_MAP, TheOddsAPIClient


MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
SHARP_SOURCES = ("pinnacle", "betfair_ex_eu")


def _insert_team_alias(conn, canonical, raw, competition, source, status="confirmed"):
    conn.execute(
        "INSERT INTO team_aliases (canonical_name, raw_name, competition_code, "
        "source, status, created_at_utc, verified_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            canonical, raw, competition, source, status, NOW.isoformat(),
            NOW.isoformat() if status == "confirmed" else None,
        ),
    )


def _odds_event(event, *, updated_at=NOW, prices=(2.1, 3.2, 3.4), sources=SHARP_SOURCES):
    return {
        "id": f"provider-{event['event_id']}",
        "home_team": event["home_team"],
        "away_team": event["away_team"],
        "commence_time": event["kickoff_utc"],
        "bookmakers": [
            {
                "key": source,
                "last_update": updated_at.isoformat(),
                "markets": [{
                    "key": "h2h",
                    "outcomes": [
                        {"name": name, "price": price}
                        for name, price in zip(
                            (event["home_team"], "Draw", event["away_team"]), prices, strict=True
                        )
                    ],
                }],
            }
            for source in sources
        ],
    }


def _plan_event(recorder, event, now=NOW):
    plans = recorder.plan([event], now)
    assert [plan.event_id for plan in plans] == [event["event_id"]]
    return plans


def _reason_codes(conn, event_id):
    return {
        row[0]
        for row in conn.execute(
            "SELECT reason_code FROM data_quality_logs WHERE entity_id = ?", (event_id,)
        )
    }


@pytest.fixture
def integration(tmp_path):
    db_path = tmp_path / "fase1.sqlite"
    teams = {
        "SP1": ("Real Madrid", "Atlético Madrid"),
        "E0": ("Manchester United", "Arsenal"),
        "I1": ("Inter", "AC Milan"),
    }
    events = {}
    with closing(get_connection(db_path)) as conn:
        apply_migrations(conn, MIGRATIONS)
        for league, (home, away) in teams.items():
            event = {
                "event_id": f"{league.lower()}-fixture",
                "competition_code": league,
                "home_team": home,
                "away_team": away,
                "kickoff_utc": (NOW + timedelta(hours=2)).isoformat(),
                "match_status": "scheduled",
                "created_at_utc": NOW.isoformat(),
                "updated_at_utc": NOW.isoformat(),
            }
            conn.execute(
                "INSERT INTO events (event_id, competition_code, home_team, away_team, "
                "kickoff_utc, match_status, created_at_utc, updated_at_utc) "
                "VALUES (:event_id, :competition_code, :home_team, :away_team, "
                ":kickoff_utc, :match_status, :created_at_utc, :updated_at_utc)",
                event,
            )
            for team in (home, away):
                # V8 ya aporta los aliases ingleses de este proveedor.
                if get_alias_status(conn, team, league, "the_odds_api") is None:
                    _insert_team_alias(conn, team, team, league, "the_odds_api")
            events[league] = event
        conn.commit()

    settings = SimpleNamespace(
        db_paths=SimpleNamespace(bets=db_path),
        active_competitions=list(teams),
        snapshot_interval_near_h=1,
        snapshot_interval_far_h=2,
        snapshot_near_window_h=6,
        snapshot_min_valid_per_event=3,
        snapshot_execution_enabled=True,
    )
    budget = RateLimitBudgetManager(settings)
    odds_client = Mock(spec_set=TheOddsAPIClient)
    return SnapshotRecorder(db_path, odds_client, budget, settings), budget, odds_client, events


def test_flujo_completo_desde_fixtures_hasta_snapshots(integration):
    recorder, _, odds_client, events = integration
    payloads = {
        SPORT_KEY_MAP[league]: [_odds_event(event)] for league, event in events.items()
    }
    odds_client.get_odds.side_effect = lambda sport_key, **_: payloads[sport_key]

    plans = recorder.plan(list(events.values()), NOW)
    assert len(plans) == 3
    results = recorder.execute(plans, NOW)

    assert {result.event_id for result in results} == {e["event_id"] for e in events.values()}
    assert [(r.status, r.rows_written, r.skip_reason) for r in results] == [
        ("valid", 6, None)
    ] * 3
    assert sorted(odds_client.get_odds.call_args_list) == sorted(
        call(sport_key, markets="h2h", regions="eu") for sport_key in payloads
    )
    with closing(get_connection(recorder.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 18
        stamps = conn.execute("SELECT DISTINCT captured_at_utc FROM snapshots").fetchall()
        assert [row[0] for row in stamps] == [NOW.isoformat()]


def test_flujo_bloquea_evento_con_alias_pending(integration):
    recorder, _, odds_client, events = integration
    event = events["E0"]
    payload = _odds_event(event)
    payload["home_team"] = "Manchester Untd"
    with closing(get_connection(recorder.db_path)) as conn:
        assert get_alias_status(conn, "Manchester United", "E0", "the_odds_api") == "confirmed"
        _insert_team_alias(
            conn, "Manchester United", "Manchester Untd", "E0", "the_odds_api", "pending"
        )
        assert resolve_odds_event_to_local(conn, payload, "E0") == event["event_id"]
        assert get_alias_status(conn, "Manchester Untd", "E0", "the_odds_api") == "pending"
        conn.commit()
    odds_client.get_odds.return_value = [payload]

    result, = recorder.execute(_plan_event(recorder, event), NOW)

    assert (result.status, result.skip_reason, result.rows_written) == (
        "gap", "team_not_confirmed", 0
    )
    with closing(get_connection(recorder.db_path)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE event_id = ?", (event["event_id"],)
        ).fetchone()[0] == 0


def test_flujo_con_datos_stale_marca_skip_reason(integration):
    recorder, _, odds_client, events = integration
    event = events["SP1"]
    odds_client.get_odds.return_value = [
        _odds_event(event, updated_at=NOW - timedelta(hours=2))
    ]

    result, = recorder.execute(_plan_event(recorder, event), NOW)

    assert (result.status, result.skip_reason) == ("gap", "stale_data")
    with closing(get_connection(recorder.db_path)) as conn:
        assert _reason_codes(conn, event["event_id"]) == {"stale_data"}
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE event_id = ? AND status = 'valid'",
            (event["event_id"],),
        ).fetchone()[0] == 0


def test_flujo_con_overround_invalido_marca_skip_reason(integration):
    recorder, _, odds_client, events = integration
    event = events["I1"]
    odds_client.get_odds.return_value = [_odds_event(event, prices=(1.9, 1.9, 1.9))]

    result, = recorder.execute(_plan_event(recorder, event), NOW)

    assert (result.status, result.skip_reason, result.rows_written) == (
        "gap", "no_odds_available", 0
    )
    with closing(get_connection(recorder.db_path)) as conn:
        assert _reason_codes(conn, event["event_id"]) == {"overround_out_of_bounds"}
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 0


def test_flujo_con_budget_agotado_no_llama_api(integration):
    recorder, budget, odds_client, events = integration
    remaining = budget.get_remaining("the_odds_api", "month")
    assert remaining > 0
    assert budget.consume("the_odds_api", "month", cost=remaining)
    assert budget.get_remaining("the_odds_api", "month") == 0

    plans = recorder.plan(list(events.values()), NOW)
    results = recorder.execute(plans, NOW)

    assert len(results) == 3
    assert [(r.status, r.skip_reason, r.rows_written) for r in results] == [
        ("skipped", "budget_exhausted", 0)
    ] * 3
    odds_client.get_odds.assert_not_called()


def test_flujo_data_health_refleja_rechazos(integration):
    recorder, _, odds_client, events = integration
    event = events["SP1"]
    # plan también cuenta sus validaciones. Hacer el plan antes de la ventana
    # deja dentro de ella exactamente las dos evaluaciones de cuotas.
    plans = _plan_event(recorder, event, NOW - timedelta(hours=25))
    odds_client.get_odds.side_effect = [
        [_odds_event(event, updated_at=NOW - timedelta(hours=2), sources=("pinnacle",))],
        [_odds_event(event, prices=(1.9, 1.9, 1.9), sources=("pinnacle",))],
    ]

    first, = recorder.execute(plans, NOW - timedelta(minutes=5))
    second, = recorder.execute(plans, NOW)

    assert (first.status, first.skip_reason) == ("gap", "stale_data")
    assert (second.status, second.skip_reason) == ("gap", "no_odds_available")
    with closing(get_connection(recorder.db_path)) as conn:
        health = get_data_health(conn, NOW, window_hours=24)
    assert health["total"] == health["rejected"] == 2
    assert health["rejection_rate"] == 1.0
    assert health["degraded"] is True
    assert set(health["reason_counts"]) == {"stale_data", "overround_out_of_bounds"}


def test_flujo_dos_capturas_temporales_distintas(integration):
    recorder, _, odds_client, events = integration
    event = events["SP1"]
    first_time = NOW - timedelta(minutes=30)
    plans = _plan_event(recorder, event, first_time)
    odds_client.get_odds.return_value = [_odds_event(event, updated_at=first_time)]

    first, = recorder.execute(plans, first_time)
    assert (first.status, first.rows_written) == ("valid", 6)
    assert recorder.get_event_status(event["event_id"])["valid"] == 1

    second, = recorder.execute(plans, NOW)
    assert (second.status, second.rows_written) == ("valid", 6)
    assert recorder.get_event_status(event["event_id"])["valid"] == 2
    with closing(get_connection(recorder.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 12


def test_flujo_plan_tolera_evento_con_kickoff_pasado(integration):
    recorder, _, odds_client, events = integration
    event = {**events["SP1"], "kickoff_utc": (NOW - timedelta(minutes=1)).isoformat()}
    with closing(get_connection(recorder.db_path)) as conn:
        conn.execute(
            "UPDATE events SET kickoff_utc = :kickoff_utc WHERE event_id = :event_id", event
        )
        conn.commit()

    assert recorder.plan([event], NOW) == []
    odds_client.get_odds.assert_not_called()
    with closing(get_connection(recorder.db_path)) as conn:
        assert _reason_codes(conn, event["event_id"]) == {"kickoff_in_past"}
