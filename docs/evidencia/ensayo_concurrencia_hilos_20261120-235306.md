# Ensayo de concurrencia OviAPI — modo `hilos`

> **MODO HILOS: un solo proceso WSGI multihilo (wsgiref). NO acredita Gunicorn gthread ni varios procesos; las comprobaciones entre procesos quedan «no ejecutadas en este modo».**

- Fecha: 2026-11-20T23:53:06-06:00 a 2026-11-20T23:53:24-06:00 (America/Mexico_City)
- Código de salida: **0**
- Commit: `f71117ee9f90f769bb4d7ba87fb973ed40d014ab` (rama `feature/luis_api004`); cambios sin commit: True (6 archivos)
- Sistema del conductor: Windows-11-10.0.26300-SP0, Python 3.13.7
- Sistema del servidor: Windows-11-10.0.26300-SP0, Python 3.13.7; versiones {'Django': '5.2.19', 'djangorestframework': '3.18.3', 'gunicorn': '27.0.1', 'psycopg': '3.3.9'}
- Comando efectivo: `python -m ensayo.servidor_hilos --puerto 51861` con `DJANGO_SETTINGS_MODULE=config.settings_ensayo`
- Perfil configurado: 1 proceso × un hilo por conexión (wsgiref ThreadingMixIn)
- Perfil reportado por cada proceso: [{'tipo': 'hilos', 'registrado_por': 'ensayo.servidor_hilos', 'clase_worker': 'wsgiref + socketserver.ThreadingMixIn (un hilo por conexión)', 'procesos_configurados': 1, 'hilos_configurados': None, 'pid_worker': 11140, 'puerto': 51861}]
- Perfil observado: 1 proceso(s); hilos por proceso {'11140': 144}
- WSGI: {'server_software': 'WSGIServer/0.2', 'multithread': False, 'multiprocess': False}
- Base: `oviapp_ensayo` (django.db.backends.postgresql, PostgreSQL 17.12, max_connections 100); CONN_MAX_AGE = 0; CONN_HEALTH_CHECKS = False; creada y borrada por el conductor
- Base sintética: Base sintética de ensayo: ranchos ficticios A=U(1) y B=U(2); cuentas qa-ensayo-us-a y qa-ensayo-us-w (rancho A) y qa-ensayo-us-b (rancho B), sin contraseña; 13 hembras con estancia abierta y folio (madre D4-PARTO U(6001)/QA-MADRE-001 en A).

## Resultados

| Estado | Comprobación | Casos | Concurrencia | Esperado | Observado |
|---|---|---|---|---|---|
| PASÓ | Identidad A/B por petición con peticiones intercaladas | A-03 (parte ejecutable), SRS §1.3.1 | peticiones=96; simultaneas_cliente=8; pausa_ms=40; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-b', 'qa-ensayo-us-w']; muestreo_paralelo=configuracion cada 100 ms | Cada respuesta trae su propia marca, cuenta, rancho y request_id; X-Request-ID = meta.request_id sin repetidos; ninguna conexión PostgreSQL compartida entre hilos | 96 peticiones (96× HTTP 200); combinaciones {'qa-ensayo-us-a→1': 20, 'qa-ensayo-us-b→2': 19, 'qa-ensayo-us-w→1': 19, 'qa-ensayo-us-a→2': 19, 'qa-ensayo-us-b→1': 19}; 0 defecto(s) |
| PASÓ | Conexiones abiertas por la aplicación (pg_stat_activity) | SRS §1.3.1 | peticiones=96; simultaneas_cliente=8; pausa_ms=40; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-b', 'qa-ensayo-us-w']; muestreo_paralelo=configuracion cada 100 ms; hilos_de_atencion_esperados=9; conn_max_age=0 | Durante ≤ 9; después ≤ 1 (incluye la conexión de la propia consulta) | máximo durante = 8 en 8 muestras; después = 1 |
| PASÓ (defecto detectado) | CANARIO: identidad en variable global del módulo | SRS §1.3.1 | peticiones=48; simultaneas_cliente=8; pausa_ms=40; intento=1; intentos_maximos=3 | El ensayo DEBE observar al menos una respuesta con la cuenta de otra petición | 22 mezcla(s) de cuenta en 48 peticiones (48× HTTP 200) |
| PASÓ | Parto de dos crías reenviado en simultáneo (misma operación) | A-06, RNF-07, ADR-005 | envios=20 simultáneos + 20 simultáneos + 1 tras el conflicto; cuenta=qa-ensayo-us-w; operation_id=00000000-0000-4000-8000-000000006005 | 41 respuestas HTTP 200 idénticas; 1 parto, 2 crías, 1 operación por cuenta | 41× HTTP 200; parto 456ce47f-0679-449c-b29c-d770a4615dd5, versión 1; conteos {'partos_madre': 1, 'crias_madre': 2, 'operaciones_con_id': 1, 'nuevas_animales': 2, 'nuevas_partos': 1, 'nuevas_crias': 2, 'nuevas_folios': 2, 'nuevas_operaciones': 1, 'nuevas_mediciones': 2} |
| PASÓ | Misma operación con otro contenido | A-06, ADR-005 | envios=10 simultáneos; cambio=birth_weight de la primera cría 3.50 → 3.60 | Todas HTTP 409 IDEMPOTENCY_CONFLICT; sin filas nuevas ni cambios al primer resultado | 10× HTTP 409 IDEMPOTENCY_CONFLICT; totales sin cambio = True |
| PASÓ | Mismo operation_id desde otra cuenta y rancho | ADR-005, A-03 (parte ejecutable) | envios=1; cuenta=qa-ensayo-us-b; mismo_operation_id=00000000-0000-4000-8000-000000006005 | HTTP 200 con un parto propio de B; la unicidad es por cuenta y operation_id | HTTP 200; parto B dfa1f0ef-8804-4625-abda-36e8df02d311 vs parto A 456ce47f-0679-449c-b29c-d770a4615dd5 |
| PASÓ | Parto cuya segunda cría es inválida a mitad de la transacción | A-06, RNF-07 | envios=10 simultáneos; defecto_de_la_segunda_cria=responsable del faltante inexistente | Todas HTTP 400 VALIDATION_ERROR; cero filas nuevas (ni parto, ni primera cría, ni operación) | 10× HTTP 400 VALIDATION_ERROR; totales sin cambio = True; {'operaciones_con_id': 0, 'partos_madre': 0, 'crias_madre': 0} |
| PASÓ | Ediciones simultáneas del mismo campo con la misma versión | A-24, ADR-005 | escritores_simultaneos=8; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-w']; campo=observations | 1 HTTP 200 y 7 HTTP 409 VERSION_CONFLICT; versión final 2 | 1× HTTP 200, 7× HTTP 409 VERSION_CONFLICT; versión final 2 |
| PASÓ | Edición de otro campo con versión vieja | A-24, ADR-005 | envios=secuencial tras la carrera; campo=color_code | 409 VERSION_CONFLICT visible sin sobrescribir (ADR-005: sin combinación automática); al reenviar con la versión vigente se aplica y conserva el cambio ganador | versión vieja → HTTP 409 VERSION_CONFLICT; vigente → HTTP 200 |
| PASÓ | Altas simultáneas con el mismo folio en el mismo rancho | RF-06, RNF-07 | altas_simultaneas=8; madres_distintas=8; folio=ENS-UNICO-001; restriccion=uniq_folio_normalizado_ranch | 1 alta confirmada, 7 HTTP 409 ANIMAL_FOLIO_CONFLICT; 1 fila en base | 1× HTTP 200, 7× HTTP 409 ANIMAL_FOLIO_CONFLICT; filas en base = 1 |
| PASÓ | El mismo folio en otro rancho es independiente | RF-06, A-03 (parte ejecutable) | envios=1 | HTTP 200 y 1 fila en el otro rancho: la unicidad del folio es por rancho | HTTP 200; filas en el otro rancho = 1 |
| NO EJECUTADA EN ESTE MODO | CANARIO: alta única protegida solo con threading.Lock | SRS §1.3.1 | claves=1; peticiones_por_clave=8; simultaneas_cliente=8; pausa_ms=50; intento=2; intentos_maximos=2 | Solo se demuestra con ≥ 2 procesos (modo gthread). En un proceso el candado sí serializa. | 2 claves; 0 con filas duplicadas; 0 duplicadas desde procesos distintos. Un solo proceso: el defecto no puede manifestarse en este modo. |
| NO EJECUTADA EN ESTE MODO | Reparto real entre procesos e hilos | SRS §1.3.1 | peticiones=96; simultaneas_cliente=8; pausa_ms=40; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-b', 'qa-ensayo-us-w']; muestreo_paralelo=configuracion cada 100 ms | ≥ 2 procesos con ≥ 2 hilos cada uno (solo en modo gthread) | 1 proceso(s); hilos distintos por proceso: pid 11140: 144. El servidor de hilos tiene un solo proceso: no acredita gthread. |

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

- identidad: {'n': 96, 'p50_ms': 133.14999999999998, 'p95_ms': 201.1, 'max_ms': 258.8}
- a06: {'n': 40, 'p50_ms': 409.85, 'p95_ms': 537.8, 'max_ms': 542.4}

Sin secretos: la clave de Django del servidor es desechable y no se registra; no se registran credenciales de PostgreSQL.
