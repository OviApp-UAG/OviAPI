# API-053 data export

The export API implements the ranch-scoped XLSX flow from DOC-002 §1.6.12.

## Routes

- `POST /api/v1/ranches/{ranch_id}/exports/` creates a durable export.
- `GET /api/v1/ranches/{ranch_id}/exports/{export_id}/` returns its manifest.
- `POST /api/v1/ranches/{ranch_id}/exports/{export_id}/download/` accepts
  `{ "part_number": 1 }` and streams that XLSX part after fresh authorization.

Creation accepts `sections` (`ANIMALS`, `STAYS`, `MEASUREMENTS`, `REPRODUCTION`),
`fecha_corte`, and optional `animal_ids`, `fecha_desde`, and `fecha_hasta`.
Exports are split into groups of at most 500 animal identities. Each part has a
file SHA-256; its hidden `Metadatos` sheet includes the data digest, issue time,
scope, cut date, schema version, and row counts. The output is an explicit field
allowlist and excludes credentials, contacts, and internal event JSON.

Creation requires `export.execute`, `export.read_allowed`, and read permission for
every requested section. Manifest and download access recheck current permission.
The export bundle and audit event are written in the same transaction.

Evidence binaries are not included because the authenticated file/S3 delivery
service is not implemented yet. Both manifest and workbook disclose this gap;
they do not emit public or permanent evidence URLs.

Focused PostgreSQL tests: `python manage.py test apps.reports`.
