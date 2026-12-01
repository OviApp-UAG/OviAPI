# API-053 data export

The export API implements the ranch-scoped XLSX flow from DOC-002 §1.6.12.

## Routes

- `POST /api/v1/ranches/{ranch_id}/exports/` creates a durable export.
- `GET /api/v1/ranches/{ranch_id}/exports/{export_id}/` returns its manifest.
- `POST /api/v1/ranches/{ranch_id}/exports/{export_id}/download/` accepts
  `{ "part_number": 1 }` and streams that XLSX part after fresh authorization.

Creation accepts `operation_id` and `sections` (`ANIMALS`, `STAYS`, `MEASUREMENTS`, `REPRODUCTION`, `HEALTH`, `FINANCES`),
`fecha_corte`, and optional `animal_ids`, `fecha_desde`, and `fecha_hasta`.
Exports are split by animal group and by row/encoded-size budget, without dropping event rows. Each part has a
file SHA-256; its hidden `Metadatos` sheet includes the data digest, issue time,
scope, cut date, schema version, and row counts. The output is an explicit field
allowlist and excludes credentials, contacts, and internal event JSON.

Creation requires `export.execute`, `export.read_allowed`, and read permission for
every requested section. Manifest and download access recheck current permission.
The export bundle and audit event are written in the same transaction.

Evidence binaries are not embedded. The manifest identifies authorized files by stable ID, hash and version and directs downloads through the authenticated file service. It never publishes an object key or permanent public URL.

The manifest dictionary describes every exported DOC-005 column. Every part contains exactly the nine DOC-005 sheets, with hidden/protected metadata and editable input sheets. Historical catalog versions remain present even when inactive. Animal selection constrains linked reproductive events; ranch-wide events appear once rather than in every fragment. Financial and health sections require their own current permission. Existing exports are accessible only to their author while their section permissions remain valid. Creation has a durable operation receipt.

The schema is `DOC-005-1.0`. An issuance origin, versions and source-row fingerprints are persisted server-side. Unchanged exported events are recognized when reimported, without creating duplicate births, measurements, treatments or entries. Changes follow versioned domain workflows; spreadsheet metadata never supplies authority. Dictionary, permitted history, parentage, reproductive-event links and partial payments are included in the complementary manifest rather than adding sheets that would break DOC-005. Overwritten historical animal scalars unavailable at the cut are blank with explicit coverage warnings, never substituted with their later values.

Focused PostgreSQL tests: `python manage.py test apps.reports`.
