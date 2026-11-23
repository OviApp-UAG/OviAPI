# Ensayo de concurrencia OviAPI — modo `gthread`

- Fecha: 2026-11-21T00:42:17-06:00 a 2026-11-21T00:42:27-06:00 (America/Mexico_City)
- Código de salida: **0**
- Commit: `None` (rama `None`); cambios sin commit: None
- Sistema del conductor: Linux-6.18.58.1-microsoft-standard-WSL2-x86_64-with-glibc2.41, Python 3.12.16
- Sistema del servidor: Linux-6.18.58.1-microsoft-standard-WSL2-x86_64-with-glibc2.41, Python 3.12.16; versiones {'Django': '5.2.19', 'djangorestframework': '3.18.3', 'gunicorn': '27.0.1', 'psycopg': '3.3.9'}
- Comando efectivo: `gunicorn config.wsgi:application --worker-class gthread --workers 2 --threads 2 --bind 127.0.0.1:57551 --config ensayo/gunicorn_ensayo.py --timeout 60 --graceful-timeout 10 --log-level info --error-logfile -` con `DJANGO_SETTINGS_MODULE=config.settings_ensayo`
- Perfil configurado: 2 procesos × 2 hilos (gthread)
- Perfil reportado por cada proceso: [{'tipo': 'gunicorn', 'registrado_por': 'post_worker_init', 'clase_worker': 'gthread', 'clase_worker_objeto': 'gunicorn.workers.gthread.ThreadWorker', 'procesos_configurados': 2, 'hilos_configurados': 2, 'pid_worker': 54, 'pid_maestro': 52}, {'tipo': 'gunicorn', 'registrado_por': 'post_worker_init', 'clase_worker': 'gthread', 'clase_worker_objeto': 'gunicorn.workers.gthread.ThreadWorker', 'procesos_configurados': 2, 'hilos_configurados': 2, 'pid_worker': 53, 'pid_maestro': 52}]
- Perfil observado: 2 proceso(s); hilos por proceso {'53': 2, '54': 2}
- WSGI: {'server_software': 'gunicorn/27.0.1', 'multithread': True, 'multiprocess': True}
- Base: `oviapp_ci_ensayo` (django.db.backends.postgresql, PostgreSQL 17.12 (Debian 17.12-1.pgdg13+1), max_connections 100); CONN_MAX_AGE = 0; CONN_HEALTH_CHECKS = False; creada y borrada por el conductor
- Base sintética: Base sintética de ensayo: ranchos ficticios A=U(1) y B=U(2); cuentas qa-ensayo-us-a y qa-ensayo-us-w (rancho A) y qa-ensayo-us-b (rancho B), sin contraseña; 13 hembras con estancia abierta y folio (madre D4-PARTO U(6001)/QA-MADRE-001 en A).

Registro de arranque de Gunicorn:

```
[2026-11-21 06:42:21 +0000] [52] [INFO] Starting gunicorn 27.0.1
[2026-11-21 06:42:21 +0000] [52] [INFO] Listening at: http://127.0.0.1:57551 (52)
[2026-11-21 06:42:21 +0000] [52] [INFO] Using worker: gthread
[2026-11-21 06:42:21 +0000] [53] [INFO] Booting worker with pid: 53
[2026-11-21 06:42:21 +0000] [54] [INFO] Booting worker with pid: 54
```

## Resultados

| Estado | Comprobación | Casos | Concurrencia | Esperado | Observado |
|---|---|---|---|---|---|
| PASÓ | Identidad A/B por petición con peticiones intercaladas | A-03 (parte ejecutable), SRS §1.3.1 | peticiones=96; simultaneas_cliente=8; pausa_ms=40; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-b', 'qa-ensayo-us-w']; muestreo_paralelo=configuracion cada 100 ms | Cada respuesta trae su propia marca, cuenta, rancho y request_id; X-Request-ID = meta.request_id sin repetidos; ninguna conexión PostgreSQL compartida entre hilos | 96 peticiones (96× HTTP 200); combinaciones {'qa-ensayo-us-a→1': 20, 'qa-ensayo-us-b→2': 19, 'qa-ensayo-us-w→1': 19, 'qa-ensayo-us-a→2': 19, 'qa-ensayo-us-b→1': 19}; 0 defecto(s) |
| PASÓ | Conexiones abiertas por la aplicación (pg_stat_activity) | SRS §1.3.1 | peticiones=96; simultaneas_cliente=8; pausa_ms=40; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-b', 'qa-ensayo-us-w']; muestreo_paralelo=configuracion cada 100 ms; hilos_de_atencion_esperados=4; conn_max_age=0 | Durante ≤ 4; después ≤ 1 (incluye la conexión de la propia consulta) | máximo durante = 4 en 8 muestras; después = 1 |
| PASÓ (defecto detectado) | CANARIO: identidad en variable global del módulo | SRS §1.3.1 | peticiones=48; simultaneas_cliente=8; pausa_ms=40; intento=1; intentos_maximos=3 | El ensayo DEBE observar al menos una respuesta con la cuenta de otra petición | 20 mezcla(s) de cuenta en 48 peticiones (48× HTTP 200) |
| PASÓ | Parto de dos crías reenviado en simultáneo (misma operación) | A-06, RNF-07, ADR-005 | envios=20 simultáneos + 20 simultáneos + 1 tras el conflicto; cuenta=qa-ensayo-us-w; operation_id=00000000-0000-4000-8000-000000006005 | 41 respuestas HTTP 200 idénticas; 1 parto, 2 crías, 1 operación por cuenta | 41× HTTP 200; parto 135c1eb5-40ab-4758-9179-718f88877291, versión 1; conteos {'partos_madre': 1, 'crias_madre': 2, 'operaciones_con_id': 1, 'nuevas_animales': 2, 'nuevas_partos': 1, 'nuevas_crias': 2, 'nuevas_folios': 2, 'nuevas_operaciones': 1, 'nuevas_mediciones': 2} |
| PASÓ | Misma operación con otro contenido | A-06, ADR-005 | envios=10 simultáneos; cambio=birth_weight de la primera cría 3.50 → 3.60 | Todas HTTP 409 IDEMPOTENCY_CONFLICT; sin filas nuevas ni cambios al primer resultado | 10× HTTP 409 IDEMPOTENCY_CONFLICT; totales sin cambio = True |
| PASÓ | Mismo operation_id desde otra cuenta y rancho | ADR-005, A-03 (parte ejecutable) | envios=1; cuenta=qa-ensayo-us-b; mismo_operation_id=00000000-0000-4000-8000-000000006005 | HTTP 200 con un parto propio de B; la unicidad es por cuenta y operation_id | HTTP 200; parto B fdbae073-1c62-4079-9b89-d6e045bc08ff vs parto A 135c1eb5-40ab-4758-9179-718f88877291 |
| PASÓ | Parto cuya segunda cría es inválida a mitad de la transacción | A-06, RNF-07 | envios=10 simultáneos; defecto_de_la_segunda_cria=responsable del faltante inexistente | Todas HTTP 400 VALIDATION_ERROR; cero filas nuevas (ni parto, ni primera cría, ni operación) | 10× HTTP 400 VALIDATION_ERROR; totales sin cambio = True; {'operaciones_con_id': 0, 'partos_madre': 0, 'crias_madre': 0} |
| PASÓ | Ediciones simultáneas del mismo campo con la misma versión | A-24, ADR-005 | escritores_simultaneos=8; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-w']; campo=observations | 1 HTTP 200 y 7 HTTP 409 VERSION_CONFLICT; versión final 2 | 1× HTTP 200, 7× HTTP 409 VERSION_CONFLICT; versión final 2 |
| PASÓ | Edición de otro campo con versión vieja | A-24, ADR-005 | envios=secuencial tras la carrera; campo=color_code | 409 VERSION_CONFLICT visible sin sobrescribir (ADR-005: sin combinación automática); al reenviar con la versión vigente se aplica y conserva el cambio ganador | versión vieja → HTTP 409 VERSION_CONFLICT; vigente → HTTP 200 |
| PASÓ | Altas simultáneas con el mismo folio en el mismo rancho | RF-06, RNF-07 | altas_simultaneas=8; madres_distintas=8; folio=ENS-UNICO-001; restriccion=uniq_folio_normalizado_ranch | 1 alta confirmada, 7 HTTP 409 ANIMAL_FOLIO_CONFLICT; 1 fila en base | 1× HTTP 200, 7× HTTP 409 ANIMAL_FOLIO_CONFLICT; filas en base = 1 |
| PASÓ | El mismo folio en otro rancho es independiente | RF-06, A-03 (parte ejecutable) | envios=1 | HTTP 200 y 1 fila en el otro rancho: la unicidad del folio es por rancho | HTTP 200; filas en el otro rancho = 1 |
| PASÓ (defecto detectado) | CANARIO: alta única protegida solo con threading.Lock | SRS §1.3.1 | claves=1; peticiones_por_clave=8; simultaneas_cliente=8; pausa_ms=50; intento=1; intentos_maximos=10 | El ensayo DEBE observar una clave duplicada creada desde procesos distintos | 1 claves; 1 con filas duplicadas; 1 duplicadas desde procesos distintos |
| PASÓ | Reparto real entre procesos e hilos | SRS §1.3.1 | peticiones=96; simultaneas_cliente=8; pausa_ms=40; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-b', 'qa-ensayo-us-w']; muestreo_paralelo=configuracion cada 100 ms | ≥ 2 procesos con ≥ 2 hilos cada uno | 2 proceso(s); hilos distintos por proceso: pid 53: 2, pid 54: 2 |

## Defectos encontrados

- Ninguno.

## Pendientes (no ejecutables hoy; no cuentan como aprobados)

- **A-03 completo: elevación propia y consulta de B rechazadas por la API** (A-03, RF-04, RNF-02): No existen endpoints de negocio con la autenticación del producto (ADR-004) ni permisos por ámbito/RBAC (Vinculo existe solo como modelo). El ensayo solo comprueba que identidad y rancho no se mezclan por petición.
- **A-06 por la ruta del producto con reserva vigente** (A-06, §11.4.7 D4-PARTO): No existe endpoint de partos del producto ni la ruta de reservas que D4-PARTO exige en línea; el ensayo usa la ruta de ensayo /api/ensayo/partos/ sobre create_birth_atomic con su propia traducción de errores.
- **A-06 offline por POST /api/v1/sync/operations/ con autorización de ensayo** (A-06, ADR-005): No existe el endpoint sync/operations ni la autorización offline de ADR-005.
- **Acuse durable de rechazos y conflictos de negocio** (ADR-005, RNF-07): create_birth_atomic revierte también la Operacion cuando el parto se rechaza; no se conserva un acuse de rechazo consultable como pide ADR-005 («resultados de negocio conocidos, incluyendo rechazo»).
- **Revisión de cuenta, sesión y permisos antes de repetir un acuse** (ADR-005): No hay sesión ni permisos del producto que revisar; el reenvío solo depende de cuenta y operation_id.
- **A-24: combinación de campos independientes o conservación de la propuesta en cliente** (A-24, RF-14): update_versioned no combina cambios (ADR-005 decide no combinar en la primera implementación); la conservación de la propuesta rechazada corresponde a móvil/web y no existe aún.
- **Reinicio controlado de Gunicorn con peticiones en curso y reintento** (SRS §1.3.1, OPS-002): No implementado en este ensayo; requiere el artefacto de despliegue de OPS-002.
- **Configuración efectiva dentro del contenedor/Compose de despliegue** (SRS §1.3.1, OPS-002): El Dockerfile arranca Gunicorn con --workers 2 y la clase sync por omisión (sin --worker-class gthread ni --threads 2) y compose.yaml lo sustituye por runserver; ajustar el arranque del contenedor es tarea de OPS-002.
- **RSS/memoria, CPU y latencias bajo carga reproducible** (RNF-05, RNF-06, OPS-010): Fuera del alcance de este ensayo funcional; las latencias registradas son solo informativas.

## Latencias informativas (no acreditan RNF de capacidad)

- identidad: {'n': 96, 'p50_ms': 111.4, 'p95_ms': 179.5, 'max_ms': 183.8}
- a06: {'n': 40, 'p50_ms': 161.45, 'p95_ms': 336.4, 'max_ms': 369.5}

Sin secretos: la clave de Django del servidor es desechable y no se registra; no se registran credenciales de PostgreSQL.
