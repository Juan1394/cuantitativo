# data/historical

Destino de los CSV descargados de football-data.co.uk (`{competition}_{season}.csv`).

Los CSV de este directorio **no se commitean** (ver `.gitignore`); solo se versiona este README.

Ingesta:

```bash
python data/ingest_historical.py [--seasons 2021 2122 2223 2324 2425] [--competitions SP1 E0 I1]
```

Las filas crudas de cada descarga se registran en `historical_imports` (con SHA-256) y en
`historical_results` (ver `migrations/0012_historical_data.sql`).
