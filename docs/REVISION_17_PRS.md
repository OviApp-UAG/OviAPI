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

## Validación realizada y pendiente

Se comprobó sintaxis Python, carga/configuración de Django sin incidencias, coherencia entre modelos y migraciones sin conectarse a la base, una única hoja final de `core` y presencia de las 17 ramas revisadas como ancestros de la integración.

**No se ejecutó ninguna prueba de esta integración ni se aplicaron migraciones a PostgreSQL.** La sesión no pudo consultar el historial aplicado del PostgreSQL local por la restricción de acceso TCP. Las evidencias de suites previas en otros documentos son históricas y no acreditan esta integración. Tampoco se probó un bucket S3 real ni se sustituye la aprobación institucional/jurídica pendiente de OviDocs. La inspección estructural de PDF no equivale a un análisis antimalware.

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
