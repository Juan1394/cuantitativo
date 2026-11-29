"""Ingesta de resultados históricos y cuotas de cierre desde football-data.co.uk.

football-data.co.uk publica un CSV por temporada y liga principal (SP1, E0, I1).
Sus columnas de cuotas incluyen la apertura de Bet365 (``B365H``/``B365D``/``B365A``)
y, en temporadas recientes, el cierre de Pinnacle (``PSCH``/``PSCD``/``PSCA``).

Limitación documentada: football-data.co.uk NO publica el timestamp exacto de
captura de ninguna cuota. Por ese motivo:

- ``match_date_utc`` usa 00:00 UTC del día del partido cuando el CSV no trae
  hora (aproximación conservadora para controles de lookahead).
- ``odds_open_available_at_utc`` se fija en 00:00 UTC del día del partido.
- ``odds_close_available_at_utc`` se fija igual a ``match_date_utc`` (kickoff
  asumido), que es la mejor aproximación disponible sin hora exacta.

La deduplicación de partidos usa
``UNIQUE(competition_code, season, match_date_utc, home_team, away_team)`` con
``INSERT OR IGNORE``, de modo que reimportar el mismo CSV es idempotente.

Los nombres de equipo NO se normalizan en :func:`parse_season_csv`; la
normalización vive en :func:`ingest_all`/:func:`ingest_competitions`, que usa
``src.radar.normalization.normalize_team_name`` y registra alias pendientes
cuando un equipo no se puede resolver.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pandas as pd

from src.logging_config import get_logger
from src.radar.normalization import normalize_team_name

logger = get_logger(__name__)

BASE_URL_TEMPLATE = "https://www.football-data.co.uk/mmz4281/{season}/{competition_code}.csv"
SUPPORTED_COMPETITIONS = ("SP1", "E0", "I1")
DOWNLOAD_TIMEOUT_SECONDS = 30.0

# Formatos de fecha admitidos en el CSV; dd/mm/yyyy es el formato histórico
# (p. ej. 13/08/2021) y yyyy-mm-dd el de las temporadas más recientes.
_DATE_FORMATS = ("%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d", "%Y/%m/%d")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _valid_odds(value: object) -> float | None:
    """Devuelve la cuota como float si es válida (> 1.0); si no, None.

    Las cuotas <= 1.0 se descartan aquí para no violar los CHECK de
    ``historical_results`` al insertar.
    """

    try:
        odds = float(value)  # NaN included here
    except (TypeError, ValueError):
        return None
    if pd.isna(odds) or odds <= 1.0:
        return None
    return odds


def _parse_match_date(raw: object) -> datetime | None:
    """Convierte la fecha del CSV en datetime UTC a las 00:00 (sin hora conocida)."""

    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.lower() == "nan":
        return None
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return parsed.replace(tzinfo=timezone.utc)
    logger.warning("unparseable_match_date raw=%r", text)
    return None


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def _parse_goals(value: object) -> int | None:
    try:
        goals = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if pd.isna(goals) or goals < 0:
        return None
    return int(goals)


def download_season(
    competition_code: str, season: str, output_dir: Path
) -> dict | None:
    """Descarga el CSV de una temporada de football-data.co.uk.

    ``season`` es el código de temporada de football-data.co.uk usado en la URL
    (p. ej. ``"2021"`` para 2020/21 o ``"2122"`` para 2022/23). Guarda el fichero
    como ``{output_dir}/{competition_code}_{season}.csv`` y devuelve un dict con
    ``file_name``, ``path``, ``checksum`` (SHA-256), ``source_url`` y ``rows``
    (filas de datos, excluida la cabecera). Devuelve ``None`` si la descarga
    falla o el contenido está vacío.
    """

    code = competition_code.strip().upper()
    if code not in SUPPORTED_COMPETITIONS:
        logger.error(
            "unsupported_competition competition_code=%s supported=%s",
            competition_code,
            list(SUPPORTED_COMPETITIONS),
        )
        return None

    source_url = BASE_URL_TEMPLATE.format(season=season, competition_code=code)
    try:
        with httpx.Client(
            timeout=DOWNLOAD_TIMEOUT_SECONDS, follow_redirects=True
        ) as client:
            response = client.get(source_url)
            response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.error(
            "download_failed competition_code=%s season=%s url=%s error=%s",
            code,
            season,
            source_url,
            exc,
        )
        return None

    content = response.content
    if not content or not content.strip():
        logger.error(
            "download_empty competition_code=%s season=%s url=%s",
            code,
            season,
            source_url,
        )
        return None

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    file_name = f"{code}_{season}.csv"
    path = output_dir / file_name
    path.write_bytes(content)

    checksum = hashlib.sha256(content).hexdigest()
    rows = max(sum(1 for line in content.splitlines() if line.strip()) - 1, 0)
    return {
        "file_name": file_name,
        "path": path,
        "checksum": checksum,
        "source_url": source_url,
        "rows": rows,
    }


def parse_season_csv(
    csv_path: Path, competition_code: str, season: str
) -> list[dict]:
    """Parsea un CSV de football-data.co.uk en filas normalizadas (sin equipos normalizados).

    Columnas leídas: ``Date``, ``HomeTeam``, ``AwayTeam``, ``FTHG``, ``FTAG``,
    ``FTR``, ``B365H``/``B365D``/``B365A`` (apertura Bet365) y ``PSCH``/``PSCD``/
    ``PSCA`` (cierre Pinnacle). Si las columnas de Pinnacle no existen o vienen
    incompletas, el cierre cae a las cuotas de Bet365 con
    ``closing_source='bet365_fallback'``.

    ``odds_open_available_at_utc`` es 00:00 UTC del día del partido y
    ``odds_close_available_at_utc`` es igual a ``match_date_utc`` (el kickoff):
    football-data.co.uk NO publica el timestamp exacto de captura, como se
    documenta en el docstring del módulo.

    Devuelve una lista de dicts con las claves de ``historical_results`` (sin
    ``imported_at_utc``, que fija :func:`import_season`). Las filas sin fecha,
    equipos, goles o resultado válidos se descartan con un warning.
    """

    csv_path = Path(csv_path)
    dataframe = pd.read_csv(csv_path, encoding="latin-1")
    dataframe.columns = [str(column).strip() for column in dataframe.columns]
    has_pinnacle = all(column in dataframe.columns for column in ("PSCH", "PSCD", "PSCA"))

    rows: list[dict] = []
    for record in dataframe.to_dict(orient="records"):
        kickoff = _parse_match_date(record.get("Date"))
        home_team = _clean_text(record.get("HomeTeam"))
        away_team = _clean_text(record.get("AwayTeam"))
        home_goals = _parse_goals(record.get("FTHG"))
        away_goals = _parse_goals(record.get("FTAG"))
        result = _clean_text(record.get("FTR")).upper()
        if (
            kickoff is None
            or not home_team
            or not away_team
            or home_goals is None
            or away_goals is None
            or result not in {"H", "D", "A"}
        ):
            logger.warning(
                "skipping_malformed_row source_file=%s date=%r home=%r away=%r",
                csv_path.name,
                record.get("Date"),
                record.get("HomeTeam"),
                record.get("AwayTeam"),
            )
            continue

        match_date_utc = kickoff.isoformat()
        odds_open = [
            _valid_odds(record.get(column)) for column in ("B365H", "B365D", "B365A")
        ]

        pinnacle_close = (
            [
                _valid_odds(record.get(column))
                for column in ("PSCH", "PSCD", "PSCA")
            ]
            if has_pinnacle
            else [None, None, None]
        )
        if all(value is not None for value in pinnacle_close):
            closing_source = "pinnacle"
            odds_close = pinnacle_close
        elif all(value is not None for value in odds_open):
            closing_source = "bet365_fallback"
            odds_close = list(odds_open)
        else:
            # Mejor esfuerzo por campo: Pinnacle si es válido, si no Bet365.
            odds_close = [
                pin if pin is not None else bet365
                for pin, bet365 in zip(pinnacle_close, odds_open)
            ]
            if any(value is not None for value in pinnacle_close):
                closing_source = "pinnacle"
            elif any(value is not None for value in odds_close):
                closing_source = "bet365_fallback"
            else:
                closing_source = None

        rows.append(
            {
                "competition_code": competition_code,
                "season": season,
                "match_date_utc": match_date_utc,
                "home_team": home_team,
                "away_team": away_team,
                "home_goals": home_goals,
                "away_goals": away_goals,
                "result": result,
                "odds_open_home": odds_open[0],
                "odds_open_draw": odds_open[1],
                "odds_open_away": odds_open[2],
                "odds_close_home": odds_close[0],
                "odds_close_draw": odds_close[1],
                "odds_close_away": odds_close[2],
                # Sin hora de apertura real: 00:00 UTC del día del partido.
                "odds_open_available_at_utc": match_date_utc,
                # football-data.co.uk no publica el instante de captura: se usa el kickoff.
                "odds_close_available_at_utc": match_date_utc,
                "closing_source": closing_source,
                "source_file": csv_path.name,
            }
        )

    return rows


def import_season(
    conn, parsed_rows: list[dict], import_meta: dict
) -> int:
    """Persiste un season ya parseado en la base de datos. Transaccional.

    Inserta (o reutiliza, si ya existe por ``file_name``) el registro en
    ``historical_imports`` y hace ``INSERT OR IGNORE`` en ``historical_results``
    para que la reimportación sea idempotente. Devuelve el número de filas
    realmente insertadas en ``historical_results``.

    Si la conexión ya está en una transacción (p. ej. abierta por el llamador),
    se ejecuta dentro de ella y el commit/rollback queda en sus manos; si no,
    la función abre y confirma su propia transacción BEGIN IMMEDIATE.
    """

    file_name = import_meta.get("file_name")
    if not file_name:
        raise ValueError("import_meta requiere 'file_name'")
    competition = import_meta.get("competition_code") or (
        parsed_rows[0]["competition_code"] if parsed_rows else None
    )
    season = import_meta.get("season") or (parsed_rows[0]["season"] if parsed_rows else None)
    if not competition or not season:
        raise ValueError(
            "import_meta requiere 'competition_code' y 'season' (o filas parseadas que los traigan)"
        )
    source_url = import_meta.get("source_url", "")
    checksum = import_meta.get("checksum") or import_meta.get("checksum_sha256", "")
    if not checksum:
        raise ValueError("import_meta requiere 'checksum'")

    imported_at_utc = _utc_now_iso()
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")

    inserted = 0
    try:
        for row in parsed_rows:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO historical_results ("
                " competition_code, season, match_date_utc, home_team, away_team,"
                " home_goals, away_goals, result,"
                " odds_open_home, odds_open_draw, odds_open_away,"
                " odds_close_home, odds_close_draw, odds_close_away,"
                " odds_open_available_at_utc, odds_close_available_at_utc,"
                " closing_source, source_file, imported_at_utc"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["competition_code"],
                    row["season"],
                    row["match_date_utc"],
                    row["home_team"],
                    row["away_team"],
                    row["home_goals"],
                    row["away_goals"],
                    row["result"],
                    row.get("odds_open_home"),
                    row.get("odds_open_draw"),
                    row.get("odds_open_away"),
                    row.get("odds_close_home"),
                    row.get("odds_close_draw"),
                    row.get("odds_close_away"),
                    row.get("odds_open_available_at_utc"),
                    row.get("odds_close_available_at_utc"),
                    row.get("closing_source"),
                    row.get("source_file", file_name),
                    imported_at_utc,
                ),
            )
            inserted += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0

        existing = conn.execute(
            "SELECT import_id FROM historical_imports WHERE file_name = ?",
            (file_name,),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO historical_imports ("
                " file_name, competition_code, season, source_url,"
                " checksum_sha256, imported_at_utc, rows_imported"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    file_name,
                    competition,
                    season,
                    source_url,
                    checksum,
                    imported_at_utc,
                    inserted,
                ),
            )
        else:
            logger.info(
                "historical_import_exists file_name=%s; resultados re-aplicados con OR IGNORE",
                file_name,
            )

        if owns_transaction:
            conn.commit()
    except BaseException:
        if owns_transaction and conn.in_transaction:
            conn.rollback()
        raise

    return inserted


def _ingest_one(conn, output_dir: Path, competition: str, season: str) -> tuple[dict | None, str | None]:
    """Descarga, parsea, normaliza e importa una pareja (competición, temporada)."""

    meta = download_season(competition, season, output_dir)
    if meta is None:
        return None, f"descarga fallida para {competition} {season}"

    parsed = parse_season_csv(Path(meta["path"]), competition, season)

    resolved_rows: list[dict] = []
    for row in parsed:
        home, _home_method = normalize_team_name(
            row["home_team"], competition, "football_data_co_uk", conn=conn
        )
        away, _away_method = normalize_team_name(
            row["away_team"], competition, "football_data_co_uk", conn=conn
        )
        if home is None or away is None:
            # normalize_team_name ya registra un alias pending para los equipos no resueltos.
            logger.warning(
                "unresolved_team competition_code=%s season=%s home=%r away=%r; fila omitida",
                competition,
                season,
                row["home_team"],
                row["away_team"],
            )
            continue
        resolved_rows.append({**row, "home_team": home, "away_team": away})

    meta = {**meta, "competition_code": competition, "season": season}
    inserted = import_season(conn, resolved_rows, meta)
    if conn.in_transaction:
        # Alias pending escritos por normalize_team_name quedaron dentro de una
        # transacción implícita; import_season se unió a ella y no confirma.
        conn.commit()

    report = {
        "competition_code": competition,
        "season": season,
        "file_name": meta["file_name"],
        "checksum": meta["checksum"],
        "source_url": meta["source_url"],
        "rows": inserted,
    }
    return report, None


def ingest_competitions(
    conn, output_dir: Path, seasons: list[str], competitions: tuple[str, ...]
) -> dict:
    """Como :func:`ingest_all` pero permite elegir las competiciones."""

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    reports: list[dict] = []
    errors: list[dict] = []
    total_rows = 0
    for competition in competitions:
        code = competition.strip().upper()
        if code not in SUPPORTED_COMPETITIONS:
            message = (
                f"competición no soportada: {competition}; "
                f"soportadas: {list(SUPPORTED_COMPETITIONS)}"
            )
            logger.error(message)
            errors.append(
                {"competition_code": competition, "season": None, "error": message}
            )
            continue
        for season in seasons:
            try:
                report, error = _ingest_one(conn, output_dir, code, season)
            except Exception as exc:  # noqa: BLE001 - se agrega al informe, no se aborta la corrida
                if conn.in_transaction:
                    conn.rollback()
                logger.exception(
                    "ingest_failed competition_code=%s season=%s", code, season
                )
                errors.append(
                    {"competition_code": code, "season": season, "error": str(exc)}
                )
                continue
            if error is not None:
                errors.append({"competition_code": code, "season": season, "error": error})
                continue
            assert report is not None
            reports.append(report)
            total_rows += report["rows"]

    return {"imports": reports, "total_rows": total_rows, "errors": errors}


def ingest_all(conn, output_dir: Path, seasons: list[str]) -> dict:
    """Ingesta todas las temporadas indicadas para SP1, E0 e I1.

    Para cada (competición, temporada) descarga el CSV, lo parsea, normaliza los
    nombres de equipo con ``normalize_team_name`` (fuente
    ``football_data_co_uk``) e inserta los resultados. Si un equipo no se puede
    resolver queda un alias ``pending`` registrado y la fila se omite.
    Devuelve ``{"imports": [...], "total_rows": int, "errors": [...]}``.
    """

    return ingest_competitions(conn, output_dir, seasons, SUPPORTED_COMPETITIONS)


def verify_lookahead_safety(conn) -> dict:
    """Verifica el orden temporal entre cuotas y kickoff.

    Comprueba que ``odds_close_available_at_utc >= match_date_utc`` y que
    ``odds_open_available_at_utc <= odds_close_available_at_utc``. Los timestamps
    con NULL se ignoran. Devuelve ``violations_close``, ``violations_open`` y
    ``sample_violations`` (hasta 5 ejemplos). Si hay violaciones, registra un
    error en el log.
    """

    violations_close = conn.execute(
        "SELECT COUNT(*) FROM historical_results"
        " WHERE odds_close_available_at_utc IS NOT NULL"
        " AND odds_close_available_at_utc < match_date_utc"
    ).fetchone()[0]
    violations_open = conn.execute(
        "SELECT COUNT(*) FROM historical_results"
        " WHERE odds_open_available_at_utc IS NOT NULL"
        " AND odds_close_available_at_utc IS NOT NULL"
        " AND odds_open_available_at_utc > odds_close_available_at_utc"
    ).fetchone()[0]

    sample_rows = conn.execute(
        "SELECT match_id, competition_code, season, match_date_utc,"
        " odds_open_available_at_utc, odds_close_available_at_utc"
        " FROM historical_results"
        " WHERE (odds_close_available_at_utc IS NOT NULL"
        "        AND odds_close_available_at_utc < match_date_utc)"
        "    OR (odds_open_available_at_utc IS NOT NULL"
        "        AND odds_close_available_at_utc IS NOT NULL"
        "        AND odds_open_available_at_utc > odds_close_available_at_utc)"
        " ORDER BY match_id"
        " LIMIT 5"
    ).fetchall()
    sample_violations = [
        {key: row[key] for key in row.keys()} for row in sample_rows
    ]

    if violations_close > 0 or violations_open > 0:
        logger.error(
            "lookahead_violations violations_close=%d violations_open=%d sample=%s",
            violations_close,
            violations_open,
            sample_violations,
        )

    return {
        "violations_close": violations_close,
        "violations_open": violations_open,
        "sample_violations": sample_violations,
    }
