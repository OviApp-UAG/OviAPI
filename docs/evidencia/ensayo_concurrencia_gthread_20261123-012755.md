# Ensayo de concurrencia OviAPI — modo `gthread`

- Fecha: 2026-11-23T01:27:55-06:00 a 2026-11-23T01:29:02-06:00 (America/Mexico_City)
- Código de salida: **0**
- Commit: `None` (rama `None`); cambios sin commit: None
- Sistema del conductor: Linux-6.18.58.1-microsoft-standard-WSL2-x86_64-with-glibc2.41, Python 3.12.16
- Sistema del servidor: Linux-6.18.58.1-microsoft-standard-WSL2-x86_64-with-glibc2.41, Python 3.12.16; versiones {'Django': '5.2.19', 'djangorestframework': '3.18.3', 'gunicorn': '27.0.1', 'psycopg': '3.3.9'}
- Comando efectivo: `gunicorn config.wsgi:application --worker-class gthread --workers 2 --threads 2 --bind 127.0.0.1:39319 --config ensayo/gunicorn_ensayo.py --timeout 60 --graceful-timeout 10 --log-level info --error-logfile -` con `DJANGO_SETTINGS_MODULE=config.settings_ensayo`
- Perfil configurado: 2 procesos × 2 hilos (gthread)
- Perfil reportado por cada proceso: [{'tipo': 'gunicorn', 'registrado_por': 'post_worker_init', 'clase_worker': 'gthread', 'clase_worker_objeto': 'gunicorn.workers.gthread.ThreadWorker', 'procesos_configurados': 2, 'hilos_configurados': 2, 'pid_worker': 104, 'pid_maestro': 102}, {'tipo': 'gunicorn', 'registrado_por': 'post_worker_init', 'clase_worker': 'gthread', 'clase_worker_objeto': 'gunicorn.workers.gthread.ThreadWorker', 'procesos_configurados': 2, 'hilos_configurados': 2, 'pid_worker': 103, 'pid_maestro': 102}]
- Perfil observado: 2 proceso(s); hilos por proceso {'103': 2, '104': 2}
- WSGI: {'server_software': 'gunicorn/27.0.1', 'multithread': True, 'multiprocess': True}
- Base: `oviapp_ci_ensayo` (django.db.backends.postgresql, PostgreSQL 17.12 (Debian 17.12-1.pgdg13+1), max_connections 100); CONN_MAX_AGE = 0; CONN_HEALTH_CHECKS = False; creada y borrada por el conductor
- Base sintética: Base sintética de ensayo: ranchos ficticios A=U(1) y B=U(2); cuentas qa-ensayo-us-a y qa-ensayo-us-w (rancho A) y qa-ensayo-us-b (rancho B), sin contraseña; 13 hembras con estancia abierta y folio (madre D4-PARTO U(6001)/QA-MADRE-001 en A); 21 cuentas de verificación (qa-ensayo-vf-NN) sin contraseña, con teléfono +52 33 1200 NNNN y correo @example.invalid declarados y sin verificar.
- API-005, configuración efectiva del servidor: {'privacy_notice_version': 'ensayo-aviso-qa-1', 'verification_delivery_backend': 'ensayo.entrega.EntregaEnsayo', 'registration_rate_limit_per_hour': 5, 'destination_resend_seconds': 60, 'destination_sends_per_hour': 5, 'destination_sends_per_day': 10, 'trusted_proxy_count': 1, 'debug': False}
- Entorno del ensayo: Ningún proceso del ensayo lee .env (PYTHON_DOTENV_DISABLED=1); el conductor solo toma DB_* del entorno o, si faltan, del .env local; conexión tomada de: entorno

Registro de arranque de Gunicorn:

```
[2026-11-23 07:27:59 +0000] [102] [INFO] Starting gunicorn 27.0.1
[2026-11-23 07:27:59 +0000] [102] [INFO] Listening at: http://127.0.0.1:39319 (102)
[2026-11-23 07:27:59 +0000] [102] [INFO] Using worker: gthread
[2026-11-23 07:27:59 +0000] [103] [INFO] Booting worker with pid: 103
[2026-11-23 07:27:59 +0000] [104] [INFO] Booting worker with pid: 104
```

## Resultados

| Estado | Comprobación | Casos | Concurrencia | Esperado | Observado |
|---|---|---|---|---|---|
| PASÓ | Identidad A/B por petición con peticiones intercaladas | A-03 (parte ejecutable), SRS §1.3.1 | peticiones=96; simultaneas_cliente=8; pausa_ms=40; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-b', 'qa-ensayo-us-w']; muestreo_paralelo=configuracion cada 100 ms | Cada respuesta trae su propia marca, cuenta, rancho y request_id; X-Request-ID = meta.request_id sin repetidos; ninguna conexión PostgreSQL compartida entre hilos | 96 peticiones (96× HTTP 200); combinaciones {'qa-ensayo-us-a→1': 20, 'qa-ensayo-us-b→2': 19, 'qa-ensayo-us-w→1': 19, 'qa-ensayo-us-a→2': 19, 'qa-ensayo-us-b→1': 19}; 0 defecto(s) |
| PASÓ | Conexiones abiertas por la aplicación (pg_stat_activity) | SRS §1.3.1 | peticiones=96; simultaneas_cliente=8; pausa_ms=40; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-b', 'qa-ensayo-us-w']; muestreo_paralelo=configuracion cada 100 ms; hilos_de_atencion_esperados=4; conn_max_age=0 | Durante ≤ 4; después ≤ 1 (incluye la conexión de la propia consulta) | máximo durante = 4 en 9 muestras; después = 1 |
| PASÓ (defecto detectado) | CANARIO: identidad en variable global del módulo | SRS §1.3.1 | peticiones=48; simultaneas_cliente=8; pausa_ms=40; intento=1; intentos_maximos=3 | El ensayo DEBE observar al menos una respuesta con la cuenta de otra petición | 13 mezcla(s) de cuenta en 48 peticiones (48× HTTP 200) |
| PASÓ | Parto de dos crías reenviado en simultáneo (misma operación) | A-06, RNF-07, ADR-005 | envios=20 simultáneos + 20 simultáneos + 1 tras el conflicto; cuenta=qa-ensayo-us-w; operation_id=00000000-0000-4000-8000-000000006005 | 41 respuestas HTTP 200 idénticas; 1 parto, 2 crías, 1 operación por cuenta | 41× HTTP 200; parto fd321a85-9b9a-4564-ab88-2c2f4bad536a, versión 1; conteos {'partos_madre': 1, 'crias_madre': 2, 'operaciones_con_id': 1, 'nuevas_animales': 2, 'nuevas_partos': 1, 'nuevas_crias': 2, 'nuevas_folios': 2, 'nuevas_operaciones': 1, 'nuevas_mediciones': 2} |
| PASÓ | Misma operación con otro contenido | A-06, ADR-005 | envios=10 simultáneos; cambio=birth_weight de la primera cría 3.50 → 3.60 | Todas HTTP 409 IDEMPOTENCY_CONFLICT; sin filas nuevas ni cambios al primer resultado | 10× HTTP 409 IDEMPOTENCY_CONFLICT; totales sin cambio = True |
| PASÓ | Mismo operation_id desde otra cuenta y rancho | ADR-005, A-03 (parte ejecutable) | envios=1; cuenta=qa-ensayo-us-b; mismo_operation_id=00000000-0000-4000-8000-000000006005 | HTTP 200 con un parto propio de B; la unicidad es por cuenta y operation_id | HTTP 200; parto B 8cf3f5fa-7bc5-4903-a1ad-88b025984a70 vs parto A fd321a85-9b9a-4564-ab88-2c2f4bad536a |
| PASÓ | Parto cuya segunda cría es inválida a mitad de la transacción | A-06, RNF-07 | envios=10 simultáneos; defecto_de_la_segunda_cria=responsable del faltante inexistente | Todas HTTP 400 VALIDATION_ERROR; cero filas nuevas (ni parto, ni primera cría, ni operación) | 10× HTTP 400 VALIDATION_ERROR; totales sin cambio = True; {'operaciones_con_id': 0, 'partos_madre': 0, 'crias_madre': 0} |
| PASÓ | Ediciones simultáneas del mismo campo con la misma versión | A-24, ADR-005 | escritores_simultaneos=8; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-w']; campo=observations | 1 HTTP 200 y 7 HTTP 409 VERSION_CONFLICT; versión final 2 | 1× HTTP 200, 7× HTTP 409 VERSION_CONFLICT; versión final 2 |
| PASÓ | Edición de otro campo con versión vieja | A-24, ADR-005 | envios=secuencial tras la carrera; campo=color_code | 409 VERSION_CONFLICT visible sin sobrescribir (ADR-005: sin combinación automática); al reenviar con la versión vigente se aplica y conserva el cambio ganador | versión vieja → HTTP 409 VERSION_CONFLICT; vigente → HTTP 200 |
| PASÓ | Altas simultáneas con el mismo folio en el mismo rancho | RF-06, RNF-07 | altas_simultaneas=8; madres_distintas=8; folio=ENS-UNICO-001; restriccion=uniq_folio_normalizado_ranch | 1 alta confirmada, 7 HTTP 409 ANIMAL_FOLIO_CONFLICT; 1 fila en base | 1× HTTP 200, 7× HTTP 409 ANIMAL_FOLIO_CONFLICT; filas en base = 1 |
| PASÓ | El mismo folio en otro rancho es independiente | RF-06, A-03 (parte ejecutable) | envios=1 | HTTP 200 y 1 fila en el otro rancho: la unicidad del folio es por rancho | HTTP 200; filas en el otro rancho = 1 |
| PASÓ (defecto detectado) | CANARIO: alta única protegida solo con threading.Lock | SRS §1.3.1 | claves=1; peticiones_por_clave=8; simultaneas_cliente=8; pausa_ms=50; intento=1; intentos_maximos=10 | El ensayo DEBE observar una clave duplicada creada desde procesos distintos | 1 claves; 1 con filas duplicadas; 1 duplicadas desde procesos distintos |
| PASÓ | Reparto real entre procesos e hilos | SRS §1.3.1 | peticiones=96; simultaneas_cliente=8; pausa_ms=40; cuentas=['qa-ensayo-us-a', 'qa-ensayo-us-b', 'qa-ensayo-us-w']; muestreo_paralelo=configuracion cada 100 ms | ≥ 2 procesos con ≥ 2 hilos cada uno | 2 proceso(s); hilos distintos por proceso: pid 103: 2, pid 104: 2 |
| PASÓ | Registro: límite por origen exacto con altas simultáneas | RF-01, Regla 2.5, SRS §1.3.1 | altas_simultaneas=12; origen=192.0.2.10; limite_por_hora=5; contactos=distintos por alta | 5 HTTP 201 con identificadores distintos y 7 HTTP 429 RATE_LIMITED con Retry-After; 5 cuentas en base | 5× HTTP 201, 7× HTTP 429 RATE_LIMITED; cuentas en base = 5; procesos ['103', '104'] |
| PASÓ | Registro: límite por red IPv6 /64 con direcciones distintas de la misma red | RF-01, Regla 2.5, SRS §1.3.1 | altas_simultaneas=12; red=2001:db8:5:1::/64; direcciones_distintas=12; limite_por_hora=5; despues=1 alta desde otra /64 | 5 HTTP 201 con identificadores distintos y 7 HTTP 429 RATE_LIMITED con Retry-After; 5 cuentas en base; después, 1 alta desde otra red /64 recibe HTTP 201 | 5× HTTP 201, 7× HTTP 429 RATE_LIMITED; cuentas en base = 5; procesos ['103', '104']; otra /64 → HTTP 201 |
| PASÓ | Registros simultáneos con el mismo teléfono y correo desde orígenes distintos | RF-01, Regla 2.1, Regla 2.5 | altas_simultaneas=8; origenes_distintos=8; mismo_telefono_y_correo=True | 8 HTTP 201 con cuentas distintas y la misma forma de respuesta; ninguna dice que el contacto existe; 8 cuentas en base | 8× HTTP 201; identificadores distintos = 8; formas = 1; cuentas en base = 8; procesos ['103', '104'] |
| PASÓ | Solicitud de código: intervalo de 60 s por cuenta y canal | Regla 2.5, SRS §1.3.1 | solicitudes_simultaneas=8; cuenta=qa-ensayo-vf-01; canal=PHONE; origenes_distintos=8 | 1 HTTP 202 sin código ni destinatario y 7 HTTP 429 RATE_LIMITED con Retry-After; 1 código entregado; después el otro canal de la misma cuenta recibe HTTP 202 | 1× HTTP 202, 7× HTTP 429 RATE_LIMITED; procesos ['103', '104']; códigos entregados = 1; correo después → HTTP 202 |
| PASÓ | Solicitud de código: límite por destino entre cuentas y orígenes distintos | Regla 2.5, SRS §1.3.1 | solicitudes_simultaneas=8; cuentas_distintas=8; origenes_distintos=8; mismo_telefono=True | 1 HTTP 202 sin código ni destinatario y 7 HTTP 429 RATE_LIMITED con Retry-After; 1 código entregado a ese destino | 1× HTTP 202, 7× HTTP 429 RATE_LIMITED; procesos ['103', '104']; códigos entregados al destino = 1 |
| PASÓ | Solicitud de código: límite de 5 por hora por origen con cuentas distintas | Regla 2.5, SRS §1.3.1 | solicitudes_simultaneas=8; cuentas_distintas=8; origen=203.0.113.50; destinos_distintos=8 | 5 HTTP 202 sin código ni destinatario y 3 HTTP 429 RATE_LIMITED con Retry-After; 5 códigos entregados | 5× HTTP 202, 3× HTTP 429 RATE_LIMITED; procesos ['103', '104']; códigos entregados = 5 |
| PASÓ | Confirmaciones simultáneas del mismo desafío con el código correcto | RF-01, Regla 2.5, RNF-07 | confirmaciones_simultaneas=10; cuenta=qa-ensayo-vf-30; canal=PHONE; codigo=correcto | 1 HTTP 200 y 9 HTTP 400 VALIDATION_ERROR idénticos; contacto verificado una vez: versión +1 y 1 auditoría PHONE_VERIFIED | 1× HTTP 200, 9× HTTP 400 VALIDATION_ERROR; versión 1 → 2; phone_verified = True; auditorías PHONE_VERIFIED = 1; procesos ['103', '104'] |
| PASÓ | Tope de 5 intentos con confirmaciones incorrectas simultáneas | Regla 2.5, RNF-07 | confirmaciones_incorrectas_simultaneas=12; cuenta=qa-ensayo-vf-40; canal=EMAIL; despues=1 confirmación con el código correcto | 12 HTTP 400 idénticos; después el código correcto también 400 con la misma respuesta; 5 intentos registrados, desafío LOCKED, contacto sin verificar | incorrectas: 12× HTTP 400 VALIDATION_ERROR; correcta después: HTTP 400 VALIDATION_ERROR; intentos = 5; estado = LOCKED; email_verified = False; procesos ['103', '104'] |
| PASÓ | Mismo teléfono: dos cuentas confirman a la vez y la primera lo conserva | RF-01, Regla 2.5, RNF-07 | confirmaciones_simultaneas=8; cuentas=['qa-ensayo-vf-50', 'qa-ensayo-vf-51']; por_cuenta=4; mismo_telefono=True; codigo=correcto (cada una el suyo) | Ninguna respuesta 5xx; exactamente una 200 y exactamente una 409 STATE_CONFLICT sin detalles, de cuentas distintas; el resto 400; al final solo la cuenta de la 200 tiene el contacto verificado (versión 2, 1 auditoría PHONE_VERIFIED); la otra queda sin cambios, con 1 auditoría PHONE_VERIFICATION_WITHHELD | 1× HTTP 200, 6× HTTP 400 VALIDATION_ERROR, 1× HTTP 409 STATE_CONFLICT; 200 de ['qa-ensayo-vf-50']; 409 de ['qa-ensayo-vf-51']; verificada al final: ['qa-ensayo-vf-50']; procesos ['103', '104'] |
| PASÓ | Respuestas de auth/ en todo el bloque API-005 | RF-01, ADR-004, DOC-002 §1.6 | rutas=auth/register, auth/phone-verifications, auth/email-verifications, auth/verifications/{id}/confirm | Ninguna 5xx ni error de transporte; todas con Cache-Control: no-store; X-Request-ID = meta.request_id sin repetidos; todo 429 con Retry-After | 93 respuestas (2× HTTP 200, 19× HTTP 201, 12× HTTP 202, 28× HTTP 400 VALIDATION_ERROR, 1× HTTP 409 STATE_CONFLICT, 31× HTTP 429 RATE_LIMITED); 5xx = 0; 0 defecto(s) |
| PASÓ | Reparto de las ráfagas de auth/ entre procesos | SRS §1.3.1 | rafagas=9; procesos_esperados=2 | Cada ráfaga atendida por ≥ 2 procesos: los límites se ejercieron entre procesos | registro_origen: 2 proceso(s); registro_ipv6: 2 proceso(s); registro_mismo_contacto: 2 proceso(s); codigo_intervalo: 2 proceso(s); codigo_destino: 2 proceso(s); codigo_origen: 2 proceso(s); confirmacion: 2 proceso(s); intentos: 2 proceso(s); contacto_en_disputa: 2 proceso(s) |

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
- **Verificación de contactos con la sesión real del producto** (RF-01, API-006, ADR-004): El inicio de sesión (API-006) no existe: el ensayo autentica las rutas reales de verificación con la cuenta sintética de ensayo (X-Ensayo-Cuenta, solo con config.settings_ensayo). No se ensaya CSRF, cookies ni 401 del autenticador definitivo.
- **Entrega de códigos por un proveedor real de SMS o correo** (RF-01, Regla 2.5): No hay proveedor. La entrega de ensayo guarda el código en la base de ensayo dentro de la transacción; no se ensayan latencia, fallos ni reintentos de un proveedor con los bloqueos tomados.
- **A-01 completo: registro, verificación e invitación a un rancho** (A-01, RF-01, RF-04): No existen inicio de sesión ni invitaciones; el ensayo cubre solo registro y verificación.
- **Límites por hora y día agotados con el paso real del tiempo** (Regla 2.5): Los 5 envíos por hora por cuenta y los 5/10 por destino requieren esperar el intervalo de 60 s entre envíos; el ensayo solo agota de golpe los límites que no dependen del intervalo (registro por origen y 5 desafíos por origen). Las fronteras de las ventanas, la vigencia de 10 minutos y los valores exactos de Retry-After se prueban en accounts/tests.py con reloj controlado.
- **Origen detrás de los proxies reales del despliegue** (Regla 2.5, OPS-002): El ensayo fija TRUSTED_PROXY_COUNT=1 y escribe X-Forwarded-For desde el conductor; la topología real de proxies del despliegue aún no existe.

## Latencias informativas (no acreditan RNF de capacidad)

- identidad: {'n': 96, 'p50_ms': 113.9, 'p95_ms': 171.3, 'max_ms': 185.0}
- a06: {'n': 40, 'p50_ms': 168.10000000000002, 'p95_ms': 296.4, 'max_ms': 326.7}
- api005_registro_origen: {'n': 12, 'p50_ms': 1200.2, 'p95_ms': 1238.4, 'max_ms': 1248.3}
- api005_registro_ipv6: {'n': 12, 'p50_ms': 1040.5, 'p95_ms': 1070.8, 'max_ms': 1075.5}
- api005_registro_mismo_contacto: {'n': 8, 'p50_ms': 348.75, 'p95_ms': 493.7, 'max_ms': 493.7}
- api005_codigo_intervalo: {'n': 8, 'p50_ms': 45.7, 'p95_ms': 65.0, 'max_ms': 65.0}
- api005_codigo_destino: {'n': 8, 'p50_ms': 52.5, 'p95_ms': 83.4, 'max_ms': 83.4}
- api005_codigo_origen: {'n': 8, 'p50_ms': 67.4, 'p95_ms': 97.3, 'max_ms': 97.3}
- api005_confirmacion: {'n': 10, 'p50_ms': 51.2, 'p95_ms': 87.3, 'max_ms': 87.3}
- api005_intentos: {'n': 12, 'p50_ms': 62.65, 'p95_ms': 92.6, 'max_ms': 99.4}
- api005_contacto_en_disputa: {'n': 8, 'p50_ms': 118.0, 'p95_ms': 141.2, 'max_ms': 141.2}

Sin secretos: la clave de Django del servidor es desechable y no se registra; no se registran credenciales de PostgreSQL.
