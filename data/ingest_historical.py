"""CLI para ingerir resultados históricos y cuotas de cierre desde football-data.co.uk.

Uso:

    python data/ingest_historical.py [--seasons 2021 2122 2223 2324 2425] [--competitions SP1 E0 I1]

Por defecto ingesta las temporadas de ``settings.historical_seasons``
(2021, 2122, 2223, 2324, 2425) para SP1, E0 e I1, guarda los CSV en
``settings.historical_data_dir`` (data/historical) y verifica el orden temporal
de las cuotas al final con :func:`verify_lookahead_safety`.

Los CSV descargados NO se commitean (ver .gitignore).

Al arrancar se informa qué competición/temporada se va a descargar; al terminar
se muestra por cada pareja: filas insertadas, checksum SHA-256 y errores. Las
descargas que fallan o devuelven cero filas de datos se reportan como error y
no abortan el resto de la corrida. El código de salida es 0 si no hubo
errores y 1 en caso contrario.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db import get_connection  # noqa: E402
from src.decision.historical import (  # noqa: E402
    SUPPORTED_COMPETITIONS,
    ingest_competitions,
    verify_lookahead_safety,
)
from src.migrations import apply_migrations  # noqa: E402

MIGRATIONS_DIR = ROOT / "migrations"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Descarga, parsea e importa resultados históricos y cuotas de "
            "football-data.co.uk a historical_results."
        )
    )
    parser.add_argument(
        "--seasons",
        nargs="+",
        default=None,
        metavar="SEASON",
        help="Códigos de temporada de football-data.co.uk; por defecto settings.historical_seasons.",
    )
    parser.add_argument(
        "--competitions",
        nargs="+",
        default=list(SUPPORTED_COMPETITIONS),
        metavar="COMPETITION",
        help=f"Competiciones a ingerir; por defecto {', '.join(SUPPORTED_COMPETITIONS)}.",
    )
    args = parser.parse_args(argv)

    from config import settings

    seasons = args.seasons if args.seasons else list(settings.historical_seasons)
    competitions = tuple(dict.fromkeys(code.strip().upper() for code in args.competitions))
    unknown = [code for code in competitions if code not in SUPPORTED_COMPETITIONS]
    if unknown:
        parser.error(
            f"competiciones no soportadas: {unknown}; soportadas: {list(SUPPORTED_COMPETITIONS)}"
        )

    output_dir = settings.historical_data_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    print("Ingesta histórica football-data.co.uk")
    print(f"  temporadas:      {', '.join(seasons)}")
    print(f"  competiciones:   {', '.join(competitions)}")
    print(f"  directorio:      {output_dir}")
    print(f"  base de datos:   {settings.db_paths.bets}")
    print("Verificando disponibilidad de datos en football-data.co.uk...")

    conn = get_connection(settings.db_paths.bets)
    try:
        ensure_migrations = apply_migrations(conn, MIGRATIONS_DIR)
        if ensure_migrations:
            print(f"  migraciones aplicadas: {', '.join(ensure_migrations)}")

        result = ingest_competitions(conn, output_dir, seasons, competitions)

        print("\nResultados por competición y temporada:")
        for item in result["imports"]:
            checksum = item["checksum"]
            rows = item["rows"]
            data_note = "sin datos" if rows == 0 else "ok"
            print(
                f"  {item['competition_code']:>3} {item['season']:<6} "
                f"filas={rows:<5} {data_note:<9} sha256={checksum[:16]}... {item['file_name']}"
            )
        for error in result["errors"]:
            season = error["season"] or "-"
            print(f"  {str(error['competition_code']):>3} {season:<6} ERROR     {error['error']}")

        total = result["total_rows"]
        print(f"\nTotal de filas importadas: {total}")
        print(f"Errores: {len(result['errors'])}")

        safety = verify_lookahead_safety(conn)
        print(
            "verify_lookahead_safety: "
            f"violations_close={safety['violations_close']} "
            f"violations_open={safety['violations_open']}"
        )
        if safety["sample_violations"]:
            print("  ejemplos:", safety["sample_violations"])

        if any(item["rows"] == 0 for item in result["imports"]):
            print("Aviso: hay competición/temporada sin datos (0 filas importadas).")

        return 1 if result["errors"] else 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
