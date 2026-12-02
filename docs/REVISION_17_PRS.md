# Revisión e integración de 17 PR de OviAPI

Rama local: `integration/api-17-prs-20261201`. Base: `origin/testing` en `7033803`.
Los 17 PR se revisaron por separado contra sus issues y el SRS de OviDocs, y se conservaron con sus correcciones en ramas locales `review/20261201-pr-N` antes de fusionarlos.

| PR | Issue | Cambios principales de la revisión |
|---|---|---|
| [84](https://github.com/OviApp-UAG/OviAPI/pull/84) | API-028 | Autorización offline, entradas tipadas, aplicación real mediante servicios y acuses durables. |
| [85](https://github.com/OviApp-UAG/OviAPI/pull/85) | API-013 | Baja efectiva al vencer el plazo, protección por fecha de registro, remisión de trámites y archivo congelado. |
| [86](https://github.com/OviApp-UAG/OviAPI/pull/86) | API-014 | Invitaciones, aceptación, asignaciones y revocación institucional; límites del delegador e invitación individual del dueño para veterinarios. |
| [87](https://github.com/OviApp-UAG/OviAPI/pull/87) | API-030 | Conflictos por versión/campo, historial suficiente para combinar y resolución con modificación real del recurso. |
| [88](https://github.com/OviApp-UAG/OviAPI/pull/88) | API-029 | Procesamiento por unidad indivisible, reintentos parciales y evidencia pendiente contrastada con la base. |
| [89](https://github.com/OviApp-UAG/OviAPI/pull/89) | API-031 | Entrega histórica restringida, recibos mínimos, rechazo posterior al corte y purga local tras recepción durable. |
| [90](https://github.com/OviApp-UAG/OviAPI/pull/90) | API-049 | Operaciones centrales, referencias autorizadas, reintentos después de pagos y separación entre compromisos y pagos. |
| [91](https://github.com/OviApp-UAG/OviAPI/pull/91) | API-050 | Animal-días elegibles, reparto de centavos, caja separada de inversión y presupuesto explícitamente planificado. |
| [92](https://github.com/OviApp-UAG/OviAPI/pull/92) | API-051 | Comandos con operación/versión, reautenticación para cierre/reapertura, ajustes y cierres emitidos inmutables. |
| [93](https://github.com/OviApp-UAG/OviAPI/pull/93) | API-052 | Importación por unidades completas, adaptadores reales, procedencia, versiones de emisión y repetición sin duplicados. |
| [94](https://github.com/OviApp-UAG/OviAPI/pull/94) | API-021 | Parto/crías atómicos, resultados y rechazos durables con auditoría, acuses y compatibilidad con sincronización. |
| [95](https://github.com/OviApp-UAG/OviAPI/pull/95) | API-020 | Archivos privados, acuses, PDF pasivo de hasta 10 MB, imágenes de hasta 5 MB y mantenimiento de cargas abandonadas de más de 24 horas. |
| [96](https://github.com/OviApp-UAG/OviAPI/pull/96) | API-044 | Cohortes y exposiciones únicas, calidad visible, conexión financiera real y nuevas versiones sin reescribir informes emitidos. |
| [97](https://github.com/OviApp-UAG/OviAPI/pull/97) | API-053 | Nueve hojas DOC-005, fragmentación, diccionario, relaciones e historial autorizado en manifiesto, evidencia autenticada y cobertura histórica explícita. |
| [98](https://github.com/OviApp-UAG/OviAPI/pull/98) | API-056 | Historial por campos y familia canónica; retirada sin acceso vivo, archivo congelado y supresiones reaplicables. |
| [99](https://github.com/OviApp-UAG/OviAPI/pull/99) | API-057 | Resolución con alcance explícito, soporte acreditado, disociación parcial/total, sesiones y reaplicación tras restauración. |
| [100](https://github.com/OviApp-UAG/OviAPI/pull/100) | API-027 | Resolución de duplicados e institucional, consolidación autorizada, alias canónico y conservación de genealogía/historial. |

## Conciliación

Se combinaron los registros de modelos, todas las rutas y configuraciones, los módulos de informes/exportación y los auxiliares de concurrencia. Se conservaron los campos institucionales y offline de `Operacion`. Se eliminaron únicamente las copias redundantes de migraciones financieras; las ramas originales permanecen en el historial. `core.0020_merge_reviewed_prs` une las diez hojas y `core.0021` concilia el estado final de operaciones.

Las escrituras financieras y la confirmación de importaciones requieren `operation_id`; los comandos de edición/cierre también requieren `base_version`. Los valores históricos que no puedan reconstruirse con certeza se declaran no disponibles. Las camadas mixtas sin condición individual suficiente se remiten a revisión, sin inventar cuáles crías fueron mortinatas. Los registros históricos inciertos permanecen en revisión durable; el canal restringido no concede lectura del rancho.

## Validación al integrar los PR

Se comprobó sintaxis Python, carga/configuración de Django sin incidencias, coherencia entre modelos y migraciones sin conectarse a la base, una única hoja final de `core` y presencia de las 17 ramas revisadas como ancestros de la integración.

Esa primera revisión de los PR terminó con validación estática. Las ejecuciones posteriores sobre PostgreSQL desechable se registran en la revisión de conformidad. Siguen pendientes la prueba con un bucket S3 real y las aprobaciones institucionales de OviDocs.

Desde PowerShell, ejecutar:

```powershell
cd C:\OviApp\OviAPI-Integration
C:\OviApp\OviAPI\.venv\Scripts\python.exe tools\verificar.py --concurrencia hilos
```

El verificador utiliza bases temporales para migraciones y pruebas, y requiere PostgreSQL accesible y un usuario capaz de crearlas. Guarda evidencia en `build/evidencia/`. Para la suite Django sin el resto del verificador:

```powershell
$env:OVIAPI_RUN_POSTGRES_VERSION_TESTS = '1'
C:\OviApp\OviAPI\.venv\Scripts\python.exe manage.py test --verbosity 2
```

El mantenimiento operativo conserva sus comandos: `vencer_bajas_afiliacion`, `purge_evidence_orphans`, `purge_import_files`, `apply_retention`, `apply_retention --reapply-suppressions` y `reapply_privacy_treatments`. Su programación en el servidor y la verificación real forman parte de la operación, no de los resultados ejecutados aquí.

Para recuperar una copia anterior a una disposición de privacidad o conservación, `manage.py privacy_recovery export <archivo-nuevo>` genera un registro mínimo firmado. Se custodia de forma protegida y separada de la base y sus copias. Antes de reabrir la base restaurada, `manage.py privacy_recovery reapply <archivo> --required-through <instante-ISO-con-zona>` comprueba firma y cobertura y reaplica las disposiciones. La operación requiere disponer de la clave de firma y registrar un corte posterior a las últimas escrituras que deban reconciliarse.

## Revisión de conformidad de la integración

Se cotejaron los 17 issues introducidos sobre la base `7033803` con sus criterios de aceptación, el SRS 1.0, las reglas de negocio, el modelo de datos y los contratos HTTP. La columna «Pendiente» distingue las brechas documentales y las comprobaciones que requieren una integración externa. Los resultados generales de Django acreditan las pruebas ejecutadas. [Backlog original](<../../docs de Ivan/Backlog GitHub/BACKLOG_COMPLETO.md>) · [SRS](../../OviDocs/requerimientos/REQUERIMIENTOS.md) · [Reglas de negocio](../../OviDocs/requerimientos/REGLAS_DE_NEGOCIO.md) · [DOC-002](../../OviDocs/arquitectura/CONTRATOS_API.md) · [DOC-003](../../OviDocs/arquitectura/MODELO_DE_DATOS.md) · [Criterios de aceptación](../../OviDocs/requerimientos/ACEPTACION.md)

| Issue | Requisitos contrastados y resultado de la revisión | Pendiente |
|---|---|---|
| API-013 · RF-02/03/07, RNF-02 | Alta independiente, afiliación vigente única, expediente acotado, baja de cinco días hábiles, corte efectivo, remisión de trámites y archivo congelado. La corrección institucional de partos aparece en la bandeja y su estado al corte queda en el expediente. | Validación integrada de A-15 y de la bandeja institucional. |
| API-014 · RF-03/04/19, RNF-02 | Invitación y delegación dentro del techo del perfil, revocación, acreditación y vínculo individual del veterinario. El emisor vigente puede localizar sus propias invitaciones y cancelar o reenviar con control de versión y acuse. | Ejecutar las regresiones de gestión institucional. |
| API-020 · RF-05/06/07, RNF-02/07 | Imágenes y PDF pasivo según los límites publicados. Entrega histórica para partos y compras, recordatorios, sustitución institucional y adjuntos tipados de corrección, filiación, clínica y movimientos. | Validación con S3 versionado real. La foto comercial de una oferta pública depende del flujo de publicación. |
| API-021 · RF-06, RNF-07 | Parto y crías en una transacción, mortinatos fuera del inventario vivo, faltantes ordenados como se declararon, mapa de identidades y reintento sin duplicar. El rechazo de negocio conserva acuse y auditoría. | El descarte de una ficha aún sin enviar se verifica en el cliente. |
| API-027 · RF-06/16/19, RNF-07 | Comparación por madre y gestación o fecha, primera captura preservada, segunda sin nuevas crías, resolución por autoridad y consolidación con alias e historial. Las correcciones generales conservan las identidades y la auditoría de las crías. | Probar los cambios combinados y la ruta separada de anulación integral si todas las crías son erróneas. |
| API-028 · RF-01/14, RNF-02/07 | Autorización de hasta siete días por cuenta y dispositivo, fecha contrastada, vigencia, permisos por ámbito, operación durable y recuperación de acuse compartida con la ruta en línea. | Comprobar extremo a extremo el dispositivo y la cola del cliente. |
| API-029 · RF-14, RNF-07 | Acuses por unidad, confirmación parcial, reenvío de ocho de diez sin duplicar, estado incompleto ante evidencia o revisión pendiente y vínculos durables entre operaciones de la cola. El canal histórico confirma por separado las fotos declaradas para partos y compras. | Validar la secuencia de captura y cargas pendientes en el cliente. |
| API-030 · RF-14, RNF-07/08 | Combinación de campos disjuntos con historial suficiente, conflicto de versión y campo, resolución por identificador central con autoridad, modificación efectiva y auditoría. Los partos protegidos tienen rutas específicas de corrección. | Ejecutar las regresiones de cambios protegidos y concurrentes. |
| API-031 · RF-04/14, RNF-02/07 | Corte posterior rechazado con acuse durable, adjudicación de capturas previas o inciertas por autoridad vigente, aplicación con autoría original y recepción de fotos declaradas. El canal histórico entrega acuses mínimos y la suspensión global requiere soporte. | Validación extremo a extremo de la cola y la purga en móvil. El canal de archivos cubre fotos de parto y compra. |
| API-044 · RF-10/16/18 | Once indicadores, cohortes y cobertura. Se corrigió la población en riesgo en el primer día de mortalidad y se prepararon regresiones para los once ejemplos de §8.1. | Ejecutar las regresiones y medir bajo carga operativa. |
| API-049 · RF-18, RNF-02/08 | Asientos y pagos en MXN, referencias a lotes y propuesta automática al confirmar una venta externa con importe, sin cobro implícito. | A-20. Las transferencias entre ranchos con precio necesitan la confirmación de API-047. |
| API-050 · RF-09/10/18 | Reparto directo por animal o lote, reparto animal-día, redondeo determinista y presupuesto en base TCO. | Ejecutar A-20. |
| API-051 · RF-18, RNF-08 | Cierre con autenticación reciente y ajuste que coteja la anulación y el vínculo real con el asiento original. Se preservan cobros, pagos y cierres. | TOTP operativo depende de API-008 y está fuera del prototipo documentado. Ejecutar A-20. |
| API-052 · RF-13, RNF-02/07 | XLSX v1, simulación sin escrituras de hechos, confirmación explícita por unidad, contrapartes sin crear usuarios y condición individual de crías. La foto de un parto nuevo se carga a su unidad tipada antes de confirmar. | Ejecutar A-21 y las regresiones de permisos, revisión e importación cruzada. |
| API-053 · RF-13, RNF-02/10 | Nueve hojas, corte, diccionario, relaciones, evidencias autenticadas y fragmentos. El manifiesto incluye la condición por cría con referencias de parto y animal para reconstruir camadas distribuidas entre hojas y archivos. | Ejecutar la regresión nueva y A-30 con el volumen y la infraestructura reales. |
| API-056 · RF-05, RNF-02/08 | Historial por campos, corte en la zona histórica del rancho y relaciones reconstruidas al congelar si la cadena de la bitácora es verificable. Conservación y reaplicación de supresiones con un registro firmado. | Los expedientes antiguos con evidencia insuficiente conservan la incertidumbre. Falta validar la restauración operativa y aprobar plazos institucionales. |
| API-057 · RF-01, RNF-02/08 | Expediente con acuse, seguimiento, soporte acreditado, disociación parcial o total, revocación de sesiones y recuperación desde un respaldo anterior al expediente. | Aprobación de DOC-007 y operación de custodia y restauración en el entorno real. |

### Iteraciones y revisión independiente

1. Se distribuyeron los requisitos por dominio y se cruzaron con la línea base de 1,012 pruebas, 11 fallos y 58 errores.
2. Los pases independientes detectaron filtración de importes en archivos de afiliación, consultas observables tras revocación, referencias de otro rancho en la comparación de partos, ampliación de delegaciones y cierres con preparación obsoleta. Se corrigieron y volvieron a revisar.
3. La primera ejecución posterior a los cambios completó 1,025 pruebas en 505.366 s con 2 fallos y 1 error. Se corrigieron la resolución de solicitudes en asociaciones suspendidas, el orden de faltantes de parto y una importación ausente en la nueva regresión. Un revisor independiente comprobó estos tres cambios antes del reintento.

Participaron el agente principal, un `architect` con `gpt-6.2-astra` para auditoría, privacidad y permisos transversales, tres `developer` con `gpt-6.2-sol` para afiliaciones, reproducción/sincronización y finanzas/reportes/XLSX, y dos `reviewer` con `gpt-6.2-sol` para los pases independientes. El agente de afiliaciones también revisó evidencia y el ensayo de partos.

### Resultado de la suite de la primera pasada

La última ejecución de `manage.py test --verbosity 2 --noinput` en PostgreSQL 17.6 desechable completó **1,025 pruebas en 501.876 s**, con **0 fallos, 0 errores y 0 omisiones**. Django aplicó las migraciones a la base temporal y su comprobación de configuración no reportó incidencias. Las dos pruebas de versionado se ejecutaron con `OVIAPI_RUN_POSTGRES_VERSION_TESTS=1`. El proceso terminó con código 0. [Registro completo](../build/evidencia/oviapi_revision_334546e655f2.log) · [Primera ejecución posterior a los cambios](../build/evidencia/oviapi_revision_9d54021ef099.log)

### Archivos modificados

- **Raíz y ensayo** `README.md`, `docs/REVISION_17_PRS.md`, `ensayo/tests.py`.
- **apps/accounts** `access_policy.py`, `test_access_policy.py`.
- **apps/associations** `members.py`, `policy.py`, `serializers.py`, `services.py`, `test_afiliaciones.py`, `test_member_management.py`, `urls.py`, `views.py`.
- **apps/auditing** `history.py`, `management/commands/privacy_recovery.py`, `retention.py`, `services.py`, `test_api056.py`, `views.py`.
- **apps/core** `domain.py`, `management/commands/purge_evidence_orphans.py`.
- **apps/finances** `commands.py`, `serializers.py`, `services.py`, `tests.py`, `views.py`.
- **apps/imports** `adapters.py`, `tests.py`, `views.py`, `workbook.py`.
- **apps/privacy** `migrations/0003_recoverable_dispositions.py`, `models.py`, `services.py`, `tests.py`.
- **apps/ranches** `views.py`.
- **apps/reports** `catalog.py`, `doc005.py`, `exports.py`, `portability.py`, `services.py`, `views.py`.
- **apps/reproduction** `births.py`, `consolidation.py`, `correction_views.py`, `duplicates.py`, `test_duplicados.py`, `urls.py`, `views.py`.
- **apps/storage** `services.py`, `test_documents.py`, `test_evidencias.py`, `views.py`.
- **apps/synchronization** `batches.py`, `conflicts.py`, `idempotency.py`, `inputs.py`, `restricted.py`, `test_api.py`, `test_dispatch.py`, `test_professionals.py`, `test_review_flows.py`, `validation.py`, `views.py`.

`tools/verificar.py` tenía cambios locales previos a esta revisión.

### Segunda pasada

- **API-020** `POST files/` admite `replaces_file_id`, `base_version` y `motivo` en multipart para sustituir evidencia con permiso de edición directa. Una carga fallida conserva el vínculo anterior. La confirmación relaciona los vínculos históricos y registra motivo y acuse.
- **API-029** `supersedes_operation_id` enlaza un rechazo propio con la operación que lo corrige. `depends_on_operation_ids` declara qué resultados necesita una captura del mismo autor y rancho. Un lote marca `WAITING` para un elemento reintentable sin acuse ni mutación. Una entrega individual en espera responde 409 sin acuse. La migración `core.0022` conserva los vínculos de las operaciones nuevas.
- **API-052** La simulación aplica los serializadores de Sanidad y Finanzas y comprueba referencias y estados sin generar hechos. La confirmación vuelve a comprobar las reglas bajo sus servicios de dominio.
- **API-053** `POST .../download/` con `Accept: application/json` emite un enlace del mismo origen ligado a la cuenta y a la parte. La descarga vuelve a comprobar los permisos. El POST sin solicitud de JSON mantiene la entrega binaria inmediata.

El agente principal implementó la sustitución y coordinó dos agentes `developer` con `gpt-6.2-sol` para XLSX, un `architect` con `gpt-6.2-astra` para sincronización y un `reviewer` con `gpt-6.2-sol`. La revisión independiente verificó atomicidad, compatibilidad de acuses y el aislamiento de las referencias. Se corrigió la espera innecesaria de unidades que dependían de un hecho ya aplicado con foto pendiente.

- **`apps/storage`** `models.py`, `services.py`, `test_evidencias.py`, `views.py`.
- **`apps/synchronization`** `batches.py`, `conflicts.py`, `idempotency.py`, `inputs.py`, `models.py`, `queue_links.py`, `test_review_flows.py`, `views.py`.
- **`apps/imports`** `adapters.py`, `preview.py`, `tests.py`, `views.py`.
- **`apps/reports`** `exports.py`, `tests.py`, `urls.py`, `views.py`.
- **Migración y documentación** `apps/core/migrations/0022_operacion_queue_links.py`, `README.md`, `docs/REVISION_17_PRS.md`.

La suite completa de la segunda pasada concluyó con **1,033 pruebas en 579.533 s**, código de salida 0, sin fallos, errores ni omisiones. Django aplicó `core.0022` en PostgreSQL 17.6 y ejecutó las dos pruebas de versionado. Se hicieron ocho pruebas adicionales frente a la primera pasada. [Registro de la segunda pasada](../build/evidencia/oviapi_revision_ad50643653e9.log)

### Adjudicación y fotos históricas

- El revisor con autoridad vigente consulta `GET sync/reviews/?ranch_id=…` y decide por `POST sync/reviews/{review_id}/resolve/` con `operation_id`, `base_version`, `decision`, `reason` y, si debe contrastar un instante incierto, `verified_capture_at`. La aprobación conserva el autor de la captura y registra a la autoridad que la admitió.
- El sobre de un parto o compra puede declarar hasta 20 fotos pendientes con `declared_evidence`, un arreglo de objetos con `file_id` y `sha256`. El manifiesto queda fijado a la identidad de la captura. Sin permiso vigente, el mismo autor y dispositivo entregan una foto admitida por `POST sync/operations/{operation_id}/evidence/`. El multipart incluye el `operation_id` de carga, `file_id` y `file`. Se comprueban formato, tamaño y huella. El acuse omite datos del rancho, ficha y archivo.
- El servicio reconoce una carga aplicada cuyo acuse normal se perdió. Si el animal se trasladó o la ficha se anuló, la entrega conserva el vínculo en el rancho de origen y su historial sin modificar la ficha actual. La cola móvil debe conservar el identificador y los bytes de cada archivo cifrados hasta el acuse durable de esa carga.
- Si caduca o se desactiva la última acreditación profesional vigente de la autorización original, tanto el reenvío como la consulta devuelven el acuse mínimo con la orden de purga local.
- La autorización offline, las decisiones de adjudicación y conflicto, los lotes y el resumen de pendientes devuelven un único envoltorio JSON. Las regresiones de captura y adjudicación leen el cuerpo HTTP renderizado.
- Se añadió la corrección directa, versionada y auditada de la hora de un parto según A-15. Fecha, gestación, filiación, crías y correcciones institucionales generales siguen pendientes.
- API-053 fragmenta las colecciones JSON grandes del manifiesto. `manifest_parts` y `fragmented_fields` conservan orden, corte y huellas. Los fragmentos se obtienen por el mecanismo autenticado de descarga y la reconstrucción se comprueba con datos sintéticos.

El agente principal implementó la recepción de archivos y el acuse de purga profesional. Un `architect` con `gpt-6.2-astra` implementó la adjudicación. Dos `developer` con `gpt-6.2-sol` completaron la corrección de hora y la fragmentación del manifiesto. Un `reviewer` con `gpt-6.2-sol` revisó de forma independiente los bloqueos, los permisos, la verificación del corte y los reintentos. Se detuvo un arranque de la suite al identificar el caso de expiración profesional, y el revisor comprobó su corrección antes de reiniciar.

La primera corrida completa de esta pasada ejecutó 1,050 pruebas en 545.033 s y arrojó cinco errores. Las cinco pruebas de archivos históricos fallaban por la misma causa: el renderizador volvía a envolver la respuesta de autorización offline. Tras corregir el contrato HTTP, los cinco casos pasaron en aislamiento. El revisor verificó la corrección y la aplicamos a los demás retornos de sincronización afectados antes de repetir la suite. [Primera corrida completa](../build/evidencia/oviapi_revision_10c73b220660.log) · [Comprobación aislada](../build/evidencia/oviapi_revision_39ebb16443e7.log)

- **`apps/synchronization`** `batches.py`, `evidence_manifest.py`, `idempotency.py`, `inputs.py`, `models.py`, `restricted.py`, `reviews.py`, `test_historical_reviews.py`, `test_professionals.py`, `urls.py`, `validation.py`, `views.py`.
- **`apps/accounts` y `apps/storage`** `apps/accounts/authentication.py`, `apps/storage/historical.py`, `apps/storage/services.py`, `apps/storage/test_historical.py`, `apps/storage/urls.py`.
- **`apps/reproduction`** `birth_corrections.py`, `births.py`, `test_birth_corrections.py`, `urls.py`.
- **`apps/reports`** `exports.py`, `portability.py`, `tests.py`.
- **Migración** `apps/core/migrations/0023_operacion_declared_evidence.py`.

La suite completa final de `manage.py test --verbosity 2 --noinput` ejecutó **1,050 pruebas en 568.896 s** en PostgreSQL 17.6 desechable, con código de salida 0 y sin fallos, errores ni omisiones. Se aplicó `core.0023`, se habilitaron las pruebas PostgreSQL de versionado y Django terminó su comprobación de configuración sin incidencias. Las pruebas comprueban el servidor con datos sintéticos. Siguen pendientes las verificaciones de cliente móvil y los ensayos operativos indicados en la tabla. [Registro de la suite final](../build/evidencia/oviapi_revision_f6afb3ed6086.log#L1325)

### Criterios de cierre que requieren un entorno de ensayo

- **API-044 y API-053, A-30.** El ensayo debe usar 50 ranchos, 50,000 animales activos, 1,000,000 de eventos y 1,000 cuentas sintéticas. La fase de carga usa 100 sesiones, 20 operaciones de negocio por segundo durante 15 minutos, y registra p95 de consultas paginadas y escrituras sin archivo, latencia local y de la foto límite, errores 5xx, recursos y conexiones. Los umbrales publicados son 2 s, 3 s, 1 s y 40 s, respectivamente, y menos de 1 % de errores de servidor. Se cotejan los 11 ejemplos de §8.1 indicando fecha de corte, población, numerador, denominador y cobertura. [Requisitos §§10.1–10.3](../../OviDocs/requerimientos/REQUERIMIENTOS.md#calidad)
- **API-020, API-053 y API-056, recuperación.** En un entorno aislado con PostgreSQL, respaldo base, WAL y S3 privado versionado, registrar el instante del incidente simulado, el corte recuperado y el instante de reanudación validada. Calcular el RPO central (≤15 min) y el RTO (≤4 h). Cotejar identidades, estancias, partos y crías, permisos, inventario, pagos y una muestra de fotos por versión y huella. Reconstruir la exportación descargada y comparar totales, relaciones, huellas y ausencia de datos de otros ranchos. El registro de recuperación incluye objetos huérfanos o faltantes. [A-30](../../OviDocs/requerimientos/ACEPTACION.md#aceptacion)
- **API-056 y API-057, privacidad.** Conservar fuera del respaldo el registro mínimo firmado de disposiciones posteriores al punto restaurado. Reaplicarlo con `privacy_recovery reapply` y el corte exigido antes de abrir el servicio. Comprobar que los contactos retirados, las sesiones revocadas y las descargas restringidas sigan inaccesibles y que se conserve la historia que corresponda. G-03 requiere identificar a responsables reales, obtener revisión institucional y disponer de su evidencia de aprobación. [DOC-007 y G-03](../../OviDocs/requerimientos/ACEPTACION.md#coordinacion-doc007)

### Pasada de implementación sin ejecutar pruebas

- **Afiliación y miembros.** `GET .../member-invitations/` muestra por páginas las invitaciones propias del administrador. `POST .../{invitation_id}/cancel/` y `.../resend/` verifican autoridad, estado, versión e identidad de operación. La aprobación de nuevas invitaciones de trabajador conserva el techo de permisos sellado para esa invitación.
- **Correcciones de partos.** `POST .../births/{id}/corrections/` aplica el cambio directo cuando corresponde. `.../correction-requests/` admite `BIRTH_CORRECTION`, campos tipados y crías identificadas por versión. Solicitud, cancelación y resolución conservan acuse y auditoría. La bandeja indica los vencimientos y el archivo de afiliación conserva el estado al corte. La sustitución de evidencia deja el archivo previo y su vínculo histórico, enlazados con la resolución.
- **Evidencia privada.** `GET /api/v1/ranches/{ranch_id}/birth-evidence-reminders/` expone recordatorios desde un día después a los responsables y los escala al dueño a los siete días. Los propósitos de corrección, filiación, clínica, evaluación reproductiva, movimiento y venta privada comprueban el destino y permiso sin completar la foto del parto o la compra. La publicación comercial pública requiere su flujo de ofertas. Los ensayos con S3 siguen pendientes.
- **Importación.** `POST .../imports/{import_id}/units/{unit_id}/evidence/` recibe en multipart los bytes correspondientes al `evidencia_ref` de esa unidad de parto. Comprueba cuenta, permisos, versión de la simulación al confirmar, identidad y huella. La carga y la admisión son operaciones separadas. `Animales.condicion_nacimiento` admite `LIVE` y `STILLBORN` en la plantilla de captura ampliada. Los libros DOC-005 v1 previos conservan el mismo lector.
- **Finanzas, reportes e historia.** La venta externa con importe genera una propuesta única sin crear un pago. El reparto directo incorpora lotes y la compensación coteja la relación con el hecho productivo anulado. Se prepararon regresiones para los once ejemplos de indicadores. El expediente histórico recupera relaciones cuando las versiones previas se pueden probar. Las colecciones complementarias del manifiesto admiten fragmentación.
- **OviMobile.** La cola SQLCipher conserva identidades y bytes por cuenta/dispositivo. Usa el acuse de cada captura y carga, hace la entrega restringida cuando corresponde y purga los datos confirmados al recibir la orden. Un retiro de un solo rancho conserva los demás ámbitos. La ruta autenticada continúa dependiendo de la composición nativa de sesión, reloj, desbloqueo y selección de fotos. La aceptación A-23 queda pendiente en dispositivo.

Las migraciones nuevas son `core.0024_financial_lot_allocations`, `core.0025_birth_correction_request` y `core.0026_import_birth_evidence`. Los cambios abarcan `apps/accounts`, `animals`, `associations`, `auditing`, `finances`, `health`, `imports`, `reports`, `reproduction` y `storage`, y el código móvil de API, sesión, captura y almacenamiento. La suite de 1,050 pruebas documentada arriba corresponde a la pasada anterior.

Intervinieron dos agentes `architect` con `gpt-6.2-astra` en reproducción y móvil, tres `developer` con `gpt-6.2-sol` en finanzas, importación e indicadores, y dos `reviewer` con `gpt-6.2-sol`. Los pases independientes corrigieron la anulación de crías, el orden de auditoría, la titularidad de la carga de importación, la reconciliación de simulaciones duplicadas, la concordancia XLSX/JSON y la purga y renovación de permisos del móvil.

Pasaron `manage.py check`, el análisis sintáctico de 107 archivos Python, el cotejo de modelos y migraciones sin conexión y `git diff --check` en ambos repositorios. `dart analyze .` terminó sin hallazgos. No se ejecutaron pruebas ni se aplicaron las migraciones. Los cambios siguen locales en `integration/api-17-prs-20261201` y `testing`.
