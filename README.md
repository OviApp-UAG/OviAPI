# OviAPI

API REST compartida de OviApp para el móvil y el portal de asociación. Base inicial con **Python 3.12, Django 5.2 LTS, Django REST Framework y PostgreSQL 17**.

## Qué incluye

API compartida para cuentas/permisos, ranchos y asociaciones, animales, reproducción, sanidad, nutrición, sincronización, finanzas, indicadores, Excel, evidencias y privacidad.

La rama local `integration/api-17-prs-20261201` reúne los PR84 a100 con sus correcciones. El [informe por PR](docs/REVISION_17_PRS.md) detalla los cambios, la conciliación de migraciones, los contratos ajustados y el comando de validación. Las escrituras financieras y las confirmaciones de importación usan `operation_id`; las ediciones y cierres requieren `base_version`.

El informe de integración registra la revisión de requisitos, los resultados de la suite para esta rama y las funcionalidades que siguen pendientes.

## Arranque con Docker Desktop

Desde la raíz del repositorio, con Docker Desktop iniciado y contenedores Linux habilitados:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Completa `DJANGO_SECRET_KEY` y `DB_PASSWORD` en `.env` con valores de desarrollo. Si ya tienes un volumen de PostgreSQL, conserva su contraseña. Después inicia los servicios:

```powershell
docker compose up --build
```

Compose ejecuta las migraciones y arranca el servidor de desarrollo con recarga automática. API y PostgreSQL están en **contenedores separados**; la DB no publica puertos y conserva datos en un volumen. Solo la API se publica en 127.0.0.1:8000.

- Estado del proceso: http://127.0.0.1:8000/api/health/
- Administrador: http://127.0.0.1:8000/admin/

Crear tu administrador local, sin cuentas ni contraseñas predefinidas:

```powershell
docker compose exec api python manage.py createsuperuser
```

Detener servicios conservando los datos:

```powershell
docker compose down
```

## Arranque con Python en tu equipo

Necesitas Python 3.12 y una instancia PostgreSQL accesible con una base y un usuario de desarrollo propios. La DB de Compose es privada; no queda accesible desde el host con esta configuración.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Completa `DJANGO_SECRET_KEY` en `.env` y ajusta las variables `DB_*` a tu PostgreSQL local. Después:

```powershell
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py createsuperuser
.\.venv\Scripts\python.exe manage.py runserver
```

No se utiliza SQLite como base del backend. Gunicorn se incluye para ejecución en Linux; en Windows se utiliza runserver durante desarrollo.

## Comprobaciones

Con las dependencias instaladas, .env configurado y PostgreSQL en ejecución, una sola orden corre configuración, migraciones (desde cero y de regreso) y todas las pruebas, y termina con una tabla de resultados:

```powershell
.\.venv\Scripts\python.exe tools\verificar.py
```

Con `--concurrencia hilos` agrega el ensayo de peticiones simultáneas en cualquier sistema; con `--concurrencia gthread`, el mismo ensayo bajo Gunicorn con 2 procesos × 2 hilos (solo Linux y macOS). Lo mismo corre en GitHub en cada Pull Request hacia `testing` o `main` (`.github/workflows/verificaciones.yml`). El detalle, los casos pendientes, los defectos encontrados y la evidencia están en [docs/VERIFICACIONES.md](docs/VERIFICACIONES.md).

Los pasos sueltos equivalentes son:

```powershell
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
.\.venv\Scripts\python.exe manage.py test
docker compose config --quiet
```

Las pruebas de contratos HTTP de core se ejecutan sin PostgreSQL. Las pruebas transaccionales requieren PostgreSQL y se habilitan como se indica abajo. Un resultado ok de /api/health/ indica que el proceso responde, no que PostgreSQL o S3 estén disponibles. Las migraciones y los módulos con datos requieren PostgreSQL en ejecución.

## Contrato de la API

El contrato común sigue DOC-002 de OviDocs en el commit `7290cde`.

### Rutas y trazabilidad

`GET /api/health/` conserva el cuerpo directo
`{"status":"ok","service":"OviAPI"}` para clientes existentes.
`GET /api/v1/health/` lo devuelve en `data`:

```json
{
  "success": true,
  "data": {"status": "ok", "service": "OviAPI"},
  "meta": {"request_id": "id-de-ejemplo"}
}
```

El servidor genera el ID de cada solicitud. En las respuestas JSON normalizadas,
`X-Request-ID` coincide con `meta.request_id`. Las respuestas sin cuerpo
conservan el encabezado.

### Paginación

Los listados paginados usan `page=1` y `page_size=25` por defecto, con tamaños de
1 a 100. Cada listado declara los filtros y ordenamientos que admite.
Una página o tamaño inválido, un parámetro repetido o uno desconocido devuelve
`400 VALIDATION_ERROR`. Una página positiva fuera de rango devuelve
`404 NOT_FOUND`.

Una colección vacía, consultada en la primera página, responde así:

```json
{
  "success": true,
  "data": [],
  "meta": {
    "request_id": "id-de-ejemplo",
    "pagination": {
      "page": 1,
      "page_size": 25,
      "total_items": 0,
      "total_pages": 1,
      "has_next": false,
      "has_previous": false
    }
  }
}
```

### Errores

Un parámetro como `page_size=101` en un listado devuelve HTTP 400:

```json
{
  "success": false,
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Corrige los datos indicados.",
    "details": [
      {"field": "page_size", "code": "OUT_OF_RANGE", "message": "El dato está fuera de los límites permitidos."}
    ]
  },
  "meta": {"request_id": "id-de-ejemplo"}
}
```

Las incidencias anidadas usan rutas como `crias[0].peso`. Una incidencia
general usa `field: null`. Cuando no hay incidencias, `details` es `[]`.
Un JSON mal formado devuelve `INVALID_REQUEST`. Una edición con una versión
distinta devuelve `VERSION_CONFLICT`, y una operación impedida por el estado
actual devuelve `STATE_CONFLICT`. Un fallo inesperado devuelve
`INTERNAL_ERROR`. Una indisponibilidad temporal controlada devuelve
`SERVICE_UNAVAILABLE`. Se preservan `Allow`, `WWW-Authenticate` y
`Retry-After` cuando aplican.

Un folio ocupado usa `AnimalFolioConflict` (`409 ANIMAL_FOLIO_CONFLICT`).
Reusar una identidad de operación con contenido distinto usa
`IdempotencyConflict` (`409 IDEMPOTENCY_CONFLICT`). El manejador construye
ambos errores con mensajes e incidencias del catálogo, sin copiar datos de
la excepción original.

Al integrar API-002, la vista que llame al servicio de parto debe capturar
`FolioConflictError` e `IdempotencyConflictError` fuera de la operación
atómica y lanzar la excepción HTTP correspondiente con `raise ... from exc`.
La comparación del contenido y la conservación del primer resultado
corresponden al servicio de dominio. Esta rama incluye la traducción de los
tipos HTTP al formato común, y la conexión con la vista queda pendiente.

### Versionado de registros

Los recursos editables que adopten el mecanismo común empiezan con `version: 1`.
Una edición debe incluir un entero JSON positivo en `base_version`. El servidor
compara la base y guarda los cambios efectivos junto con el incremento de versión
en una transacción. Una base ausente o inválida devuelve `400 VALIDATION_ERROR`.
Una base distinta devuelve `409 VERSION_CONFLICT`. Una edición sin cambios
efectivos conserva la versión.

Para ejecutar las pruebas transaccionales, usa una instancia PostgreSQL de
desarrollo accesible con un usuario capaz de crear la base desechable de Django:

```powershell
$env:OVIAPI_RUN_POSTGRES_VERSION_TESTS = '1'
.\.venv\Scripts\python.exe manage.py test --verbosity 2
```

El recurso y las rutas de ensayo se usan solo en la suite. La tabla de ensayo se
crea en la base desechable de Django y no requiere migraciones de la aplicación.

## API-002: esquema y datos sintéticos

Con los servicios de Docker iniciados, los comandos de API-002 son:

```powershell
docker compose exec api python manage.py migrate
```

Aplica el esquema inicial de `accounts` y `core` en PostgreSQL.

```powershell
docker compose exec api python manage.py load_d4_parto --confirm
```

Carga el escenario sintético D4-PARTO de desarrollo de forma idempotente. El comando requiere `--confirm` y se bloquea cuando `DEBUG=False`; no debe ejecutarse en producción.

```powershell
docker compose exec api python manage.py test
```

Ejecuta la suite de 36 pruebas de modelos y restricciones de A-04, pertenencia de estancias, registro de faltantes, validación de horas, transacciones e idempotencia de A-06, carga sintética, concurrencia, rollback y clasificación de conflictos.

## API-005: registro y verificación

Implementa RF-01 (registro y verificación de contactos), las reglas 2.1 y 2.5
de `OviDocs/requerimientos/REGLAS_DE_NEGOCIO.md` y las rutas de DOC-002 §1.6.3.
Todas las respuestas usan el envoltorio común. Toda respuesta bajo
`/api/v1/auth/` lleva `Cache-Control: no-store`, también los 404 de ruta, los
400 de middleware y los 500 (`apps.accounts.middleware.AuthNoStoreMiddleware`).

### Rutas

| Ruta | Acceso | Entrada exacta | Resultado |
|---|---|---|---|
| `POST /api/v1/auth/register/` | Pública, sin sesión ni CSRF | `nombre`, `telefono`, `email`, `password`, `privacy_notice_version`, `privacy_accepted` | 201 Usuario propio: `id`, `version`, `created_at`, `updated_at`, `nombre`, `telefono`, `email`, `phone_verified`, `email_verified`, `memberships: []`. No crea sesión |
| `POST /api/v1/auth/phone-verifications/` | Cuenta autenticada y activa | `telefono` | 202 Desafio: `challenge_id`, `status: PENDING`, `expires_at` |
| `POST /api/v1/auth/email-verifications/` | Cuenta autenticada y activa | `email` | 202 Desafio |
| `POST /api/v1/auth/verifications/{challenge_id}/confirm/` | Cuenta dueña del desafío | `code` | 200 `challenge_id`, `status: VERIFIED`, `channel`, `verified_at` |

Cualquier campo no enumerado (por ejemplo `profile`, `permissions` o `is_staff`)
devuelve `400 VALIDATION_ERROR`. No hay conversiones implícitas de tipo:
`privacy_accepted` debe ser el booleano `true` y los textos deben ser cadenas.
Un cuerpo que no se puede interpretar (JSON mal formado, más de 32 niveles de
anidamiento o cadenas con sustitutos UTF-16 sueltos) devuelve `400 INVALID_REQUEST`
(`accounts.parsers.SafeJSONParser`). `{challenge_id}` admite cualquier
representación válida de UUID, mayúsculas incluidas; lo demás es `404 NOT_FOUND`.

### Reglas aplicadas

- **Identidad.** `id` es un UUID público (`public_id`); la llave interna no se
  publica. `username` es un valor técnico opaco generado por el servidor; nadie
  inicia sesión con él.
- **Contactos.** `telefono` admite solo `+`, dígitos ASCII y los separadores
  espacio, guion y paréntesis (sin extensiones, control ni dígitos de otros
  alfabetos), se normaliza con `phonenumbers` a E.164 y no se supone país.
  `email` se valida, admite hasta 254 caracteres (más es `OUT_OF_RANGE`) y debe
  ser ASCII completo: se rechazan partes locales y dominios no ASCII (por
  ejemplo el signo Kelvin U+212A o la s larga U+017F), así que los dominios
  internacionalizados no se admiten por ahora. El dominio se guarda en
  minúsculas. Hay una sola forma canónica de comparación: E.164 para el teléfono
  y la dirección en minúsculas ASCII para el correo; la usan la restricción
  (`Lower('email')`), la búsqueda de titulares, la llave del bloqueo y la huella
  del destino.
- **Nombre.** 2–120 caracteres recortados, sin caracteres de control ni
  separadores de línea y con al menos un carácter visible (no solo caracteres de
  ancho cero).
- **Sin enumeración de cuentas.** El registro siempre crea una cuenta nueva,
  aunque el teléfono o el correo ya estén declarados o verificados por otra; la
  respuesta tiene la misma forma y nunca dice que el contacto «ya existe». Un
  contacto sin verificar es solo una declaración: la base exige unicidad solo
  entre teléfonos verificados (`uniq_verified_phone`) y correos verificados sin
  distinguir mayúsculas (`uniq_verified_email`).
- **Contacto ya verificado en otra cuenta.** La confirmación ordinaria nunca
  cambia a otra cuenta: quien ya tiene el contacto verificado lo conserva, con
  su fecha y su versión, y no se le bloquea, modifica ni audita. A quien
  confirma con el código correcto se le gasta el código (desafío `WITHHELD`), su
  contacto sigue sin verificar y recibe `409 STATE_CONFLICT` sin detalles: la
  respuesta no dice qué cuenta es ni da datos suyos. El intento queda en
  `Auditoria` solo en la cuenta que confirma (`PHONE_VERIFICATION_WITHHELD` o
  `EMAIL_VERIFICATION_WITHHELD`). Antes del código correcto todo responde igual
  exista o no otra cuenta. Reasignar un contacto exige un procedimiento propio
  con autorización, aviso y trazabilidad, que no existe todavía (API-007).
- **Contraseñas.** 15 a 128 caracteres, sin recortar ni normalizar, con los
  validadores de Django (similitud, mínimo 15, máximo 128 propio, no formada
  solo por espacios, comunes y solo numéricas) y hash PBKDF2. Nunca se devuelven
  ni se escriben en bitácoras.
- **Aviso de privacidad.** `privacy_notice_version` debe ser igual a
  `PRIVACY_NOTICE_VERSION`. Sin versión configurada el registro responde
  `503 SERVICE_UNAVAILABLE` y no crea cuentas. La fecha de aceptación la fija el
  servidor. Con `DJANGO_DEBUG=false` el servidor no arranca si la versión empieza
  con el prefijo de desarrollo `dev-` (`ImproperlyConfigured`).
- **Desafíos (regla 2.5).** Código numérico de 6 dígitos generado con
  `secrets`; se guarda solo su huella HMAC ligada al id del desafío. El contacto
  tampoco se guarda en claro en el desafío: solo su huella HMAC canónica.
  Vigencia de 10 minutos (a los 10:00 exactos ya venció), máximo 5 intentos, un
  solo uso. Un código nuevo invalida el anterior del mismo canal. Antes de
  contar un intento se recortan los espacios de los extremos y se exigen
  exactamente 6 dígitos ASCII; otro formato es `400 INVALID_FORMAT` y no
  consume intento. No se convierte a entero (se conservan los ceros).
- **Límites de envío.** Todos son ventanas móviles respaldadas por la base; los
  rechazos no prolongan la espera. Exceder cualquiera devuelve el mismo
  `429 RATE_LIMITED` con `Retry-After`.

  | Ámbito | Límite |
  |---|---|
  | Cuenta y canal | 60 s entre envíos |
  | Cuenta (todos los canales) | 5 por hora |
  | Origen | 5 por hora |
  | Destino (huella del contacto, todas las cuentas y orígenes) | 60 s entre envíos, 5 por hora y 10 por día (configurables) |

  El límite por destino evita que muchas cuentas que declaran el mismo número,
  desde muchos orígenes, bombardeen a la víctima con mensajes o repartan la
  fuerza bruta del código: con 10 desafíos diarios de 5 intentos, un destino
  admite como máximo 50 intentos al día contra 10⁶ códigos posibles.
- **Respuesta genérica.** Código incorrecto, vencido, usado, sustituido o
  bloqueado devuelven el mismo `400 VALIDATION_ERROR` en `code`. Un desafío de
  otra cuenta devuelve `404 NOT_FOUND` igual que uno inexistente. El valor
  enviado debe coincidir con el contacto declarado (si no, `400`); un contacto
  ya verificado devuelve `409 STATE_CONFLICT`. Una cuenta suspendida o cerrada
  recibe `403 PERMISSION_DENIED`. El código correcto de un contacto que otra
  cuenta conserva verificado devuelve `409 STATE_CONFLICT` sin detalles.
- **Origen.** IPv4 completa; IPv6 agrupada por su prefijo /64 (una conexión
  doméstica suele recibir un /64 completo). Con `TRUSTED_PROXY_COUNT=0` se usa
  solo `REMOTE_ADDR`. Con N > 0 se toma la N-ésima dirección de
  `X-Forwarded-For` contando desde la derecha; si el encabezado falta, está mal
  formado o trae menos de N saltos se usa `REMOTE_ADDR`, de modo que el cliente
  no puede elegir su origen. Solo se guarda la huella HMAC (clave derivada de
  `DJANGO_SECRET_KEY`); la IP nunca queda en claro.
- **Errores controlados.** Una violación de unicidad al confirmar se revierte y
  responde `409 STATE_CONFLICT`; la bitácora recibe solo el nombre de la
  restricción. Un fallo inesperado del proveedor de entrega se revierte y
  responde 503; la bitácora recibe solo el tipo de excepción, nunca destino ni
  código.
- **Concurrencia.** Los límites usan la base, no la memoria del proceso. Orden
  fijo de bloqueo en todas las operaciones: primero bloqueos consultivos de
  PostgreSQL (origen → destino), después la fila de la cuenta propia y al final
  filas de desafíos. Registro: origen. Solicitud: origen → destino → cuenta →
  desafíos. Confirmación: destino → cuenta propia → desafío; las demás cuentas
  con ese contacto verificado solo se consultan, nunca se bloquean. Varios workers de Gunicorn comparten los mismos límites.

#### El 429 por destino y la enumeración

Solo puede recibir el 429 por destino quien está autenticado y declaró ese
mismo contacto en su cuenta. Esa persona sí puede notar que no pidió códigos
recientemente y aun así recibe 429; de eso puede deducir que **alguien** pidió un
código para ese contacto en la última hora o el último día. No sabe quién, ni
cuántas cuentas lo declararon, ni si alguna lo tiene verificado (una cuenta
verificada no pide códigos, así que no consume el cupo), ni obtiene datos de
otra cuenta. La respuesta es idéntica a la de los demás límites (mismo código,
mensaje y forma); solo cambia el valor de `Retry-After`. Lo aceptamos porque el
dato es mínimo, exige registrar y autenticar una cuenta con ese contacto, y
ocultarlo obligaría a quitar el límite por destino, que es la protección contra
el bombardeo y la fuerza bruta distribuida. Un 429 no envía mensaje ni consume
cupo, así que sondear no molesta al titular.

### Configuración nueva

| Variable | Omisión segura | Uso |
|---|---|---|
| `PRIVACY_NOTICE_VERSION` | vacía (registro 503) | Versión vigente del aviso. `.env.example` trae `dev-provisional-0`, solo para desarrollo: el texto real del aviso aún no existe |
| `CONTACT_VERIFICATION_REQUIRED` | `true` | En la demo, `false` permite usar una cuenta sin verificar teléfono/correo. No marca contactos como verificados ni concede acceso a ranchos |
| `VERIFICATION_DELIVERY_BACKEND` | `accounts.delivery.EntregaNoDisponible` | Entrega de códigos. La predeterminada responde 503 sin crear desafío ni consumir límites. `accounts.delivery.EntregaConsola` escribe el código en el registro del servidor (destino enmascarado) y se niega a funcionar con `DJANGO_DEBUG=false` |
| `REGISTRATION_RATE_LIMIT_PER_HOUR` | `10` | Altas por origen en una hora móvil |
| `VERIFICATION_DESTINATION_RESEND_SECONDS` | `60` (mínimo 60) | Intervalo entre envíos al mismo destino |
| `VERIFICATION_DESTINATION_SENDS_PER_HOUR` | `5` | Envíos por destino en una hora móvil |
| `VERIFICATION_DESTINATION_SENDS_PER_DAY` | `10` | Envíos por destino en 24 h móviles |
| `TRUSTED_PROXY_COUNT` | `0` | Número exacto de proxies propios (nginx, balanceador) delante de la API. Déjalo en 0 con `runserver` o acceso directo; ponlo en N solo cuando haya exactamente N proxies que agreguen `X-Forwarded-For`. Un valor mayor que el real permite al cliente elegir su origen |

No existe código fijo, código maestro, parámetro de omisión ni otro atajo. Los
límites por cuenta y por origen vienen de la regla 2.5 y no son configurables. Se agregó la
dependencia `phonenumbers`. Las migraciones `accounts.0003`–`0005` agregan los
campos y tablas y asignan un `public_id` distinto a las cuentas existentes.

### Cómo se prueba

```powershell
.\.venv\Scripts\python.exe manage.py test accounts
```

Las pruebas corren contra PostgreSQL. Cubren la forma exacta de cada respuesta,
campos ausentes y extra, tipos, normalización, longitudes de contraseña, el
registro duplicado sin revelar existencia, límites con `Retry-After`, la huella
del origen, los límites y fronteras de los desafíos con un reloj controlado
(`unittest.mock.patch` sobre `apps.accounts.services.now`), el contacto ya
verificado en otra cuenta con rancho y vínculo (lo conserva, sin cambios),
las restricciones de base, la migración de `public_id` y concurrencia real con
hilos y conexiones separadas (confirmaciones simultáneas, solicitudes
simultáneas por cuenta, origen y destino, intentos fallidos simultáneos,
registros simultáneos, varias cuentas confirmando el mismo contacto y dos
cuentas que piden a la vez el contacto que la otra conserva; esta última ya no
compite por ningún bloqueo, porque no se bloquean filas ajenas). También cubren el límite
por destino, el origen IPv6 /64 y los proxies de confianza, correos Unicode
equivalentes, JSON anidado o con sustitutos, variantes de formato del código,
`no-store` en 404/400/500, la configuración de desarrollo rechazada sin DEBUG,
fallos del proveedor y que ni la bitácora ni `Auditoria` contengan IP, teléfono,
correo, contraseña o código. La entrega en las pruebas usa un buzón en memoria
definido solo en la suite.

Esas pruebas de concurrencia corren con hilos dentro de un proceso. Bajo el
servidor de despliegue, con Gunicorn `gthread` de 2 procesos × 2 hilos, lo
comprueba el ensayo de concurrencia (`docs/VERIFICACIONES.md`):

```bash
python tools/verificar.py --concurrencia gthread    # Linux, macOS, CI o Docker
```

```powershell
.\.venv\Scripts\python.exe tools\verificar.py --concurrencia hilos   # Windows: un proceso, no acredita gthread
```

El ensayo usa las rutas reales de `auth/` con ráfagas simultáneas repartidas
entre los dos procesos y comprueba: el límite de registro por origen exacto y
por red IPv6 /64 (exactamente 5 altas y el resto `429` con `Retry-After`);
altas simultáneas con el mismo teléfono y correo (todas 201, cuentas distintas,
sin revelar existencia); el intervalo de 60 s por cuenta y canal, el límite por
destino entre cuentas y orígenes distintos y los 5 desafíos por hora por origen
(exactamente los aceptados que corresponden y los mismos códigos entregados);
confirmaciones simultáneas del mismo desafío (una sola 200, `version` +1, una
auditoría); el tope de 5 intentos con confirmaciones incorrectas simultáneas
(después el código correcto también se rechaza); el mismo teléfono confirmado
a la vez por dos cuentas (sin 5xx, una 200 y una 409 de cuentas distintas; la
primera lo conserva y la otra queda sin cambios), y en todo el bloque cero 5xx, `Cache-Control: no-store` y `X-Request-ID`
igual a `meta.request_id`. Solo con `config.settings_ensayo`, las rutas de
verificación aceptan una cuenta sintética de ensayo (no hay inicio de sesión) y
los códigos se entregan a un buzón en la base de ensayo; nada de eso existe en
la configuración normal y no hay atajo en `accounts/`.

### Límites y pendientes

- **Sin proveedor de SMS ni correo no hay verificación real.** Por omisión pedir
  un código responde 503. Conforme a SRS §1.1 la demostración no afirma
  identidades verificadas.
- **Sesiones del producto.** API-006 agrega autenticación JWT con consulta en
  línea de cuenta/sesión; las rutas de verificación aceptan el Bearer de una sesión
  activa. `config.settings_ensayo` conserva su autenticador sintético aislado para
  las pruebas de concurrencia.
- **Contraseñas comprometidas.** La regla 2.5 exige bloquearlas; requiere un
  servicio externo y no está implementado. `CommonPasswordValidator` solo usa la
  lista local de Django.
- **Sin procedimiento para reasignar un contacto.** Quien recibe un número
  reciclado que la cuenta anterior dejó verificado puede registrarse y pedir
  códigos, pero no verificarlo: la confirmación responde 409 y la cuenta
  anterior lo conserva. Liberarlo o reasignarlo corresponde al cambio seguro de
  contactos y a la recuperación (API-007), con su autorización, su aviso a los
  canales previos y su rastro. Hasta entonces no hay salida para ese caso.
- **Quien demuestra la posesión sabe que otra cuenta lo tiene verificado.** El
  409 no dice cuál ni da datos suyos, y solo lo recibe quien presentó el código
  correcto enviado a ese contacto. Ocultarlo también exigiría responder 200 sin
  verificar, que sería afirmar algo falso.
- **Sin aviso a la cuenta que conserva el contacto.** No se le avisa de que otra
  persona demostró tener su teléfono o correo (no hay proveedor de SMS ni
  correo); el rastro queda solo en la cuenta que lo intentó.
- **Agotar el cupo de un destino retrasa a su dueño.** Un atacante que declare
  el número de otra persona puede consumir el cupo de envíos de ese destino
  (10 al día) y retrasar a su dueño legítimo mientras dure el ataque. Es
  temporal (ventanas móviles), no un bloqueo permanente, pero no hay forma de
  distinguir al dueño mientras su contacto no esté verificado.
- **Proxies.** `TRUSTED_PROXY_COUNT` debe coincidir con la infraestructura real
  (OPS). Si se deja en 0 detrás de un proxy, todos los clientes comparten un
  origen; si se pone mayor que el real, el cliente puede elegir su origen.
- **Detección de patrones de abuso** más allá de los límites (regla 2.5) no está
  implementada.
- **Entrega dentro de la transacción.** Con un proveedor real el envío ocurre
  dentro de la transacción y con los bloqueos tomados; hay que revisarlo (tiempo
  de respuesta, reintentos, envío fuera de la transacción) cuando exista
  proveedor.
- **Dominios internacionalizados** (correo con dominio no ASCII) se rechazan;
  admitirlos requiere convertirlos a punycode de forma correcta.
- Recuperación de cuenta, cambios/reasignación de contacto y MFA pertenecen a
  issues posteriores; el prototipo no integra proveedores ni códigos OTP/TOTP.
- **Lo que el ensayo bajo Gunicorn aún no comprueba.** La verificación con la
  sesión real del producto (se usa la autenticación de ensayo), la entrega por
  un proveedor real (latencia y fallos con los bloqueos tomados), el escenario
  A-01 completo con invitaciones, los límites por hora y por día agotados con el
  paso real del tiempo (5 envíos por cuenta, 5/10 por destino; con reloj
  controlado solo en `accounts/tests.py`), la vigencia de 10 minutos y el origen
  detrás de los proxies reales del despliegue (el ensayo fija
  `TRUSTED_PROXY_COUNT=1` y escribe `X-Forwarded-For` él mismo).
- **Bloqueo del desafío redundante hoy.** Al confirmar, el `select_for_update`
  del desafío está cubierto por el bloqueo del destino y el de la fila de la
  cuenta: quitarlo solo no hace fallar ninguna prueba ni el ensayo. Quitar el
  bloqueo del destino sí lo detecta el ensayo (el mismo teléfono en disputa
  recibe dos `409` en lugar de uno).
- **`.env` de desarrollo con `DJANGO_DEBUG=false`.** El `.env` que trae
  `PRIVACY_NOTICE_VERSION=dev-provisional-0` impide arrancar con DEBUG falso,
  como debe. Por eso la corrida en Docker que monta el repositorio usa
  `PYTHON_DOTENV_DISABLED=1`, y el ensayo de concurrencia nunca lee `.env`.

## API-006: sesiones por dispositivo

Implementa el acceso por identificador verificado, sesiones centralizadas por dispositivo,
renovación rotatoria y revocable, bloqueo web por inactividad, reautenticación y perfil propio
(RF-01, RNF-02, ADR-004 v1.0 y DOC-002 §1.6.3). No implementa verificación OTP/SMS ni TOTP/MFA;
`django-otp` queda fuera del prototipo.

Todas las rutas usan `SafeJSONParser`, `StrictSerializer` para cuerpos y el envoltorio común.
Las respuestas bajo `/api/v1/auth/` llevan `Cache-Control: no-store`.
`device_id` exige una cadena UUID v4 canónica con guiones (mayúsculas admitidas,
salida en minúsculas); no acepta números, UUID nulos u otras versiones. El
`refresh_token` enviado en JSON a renovación o cierre admite de 1 a 4,096 caracteres.

### Rutas

| Ruta | Acceso | Entrada | Resultado |
|---|---|---|---|
| `POST /api/v1/auth/login/` | Público; WEB protegido por CSRF | `identifier`, `password`, `client_type`, `device_id`, `device_name?` | 200 con Bearer (15 min), `session_id` y usuario. Móvil recibe `refresh_token` JSON; WEB recibe cookie HttpOnly |
| `POST /api/v1/auth/refresh/` | Refresh actual; WEB/cookie requiere CSRF | `refresh_token` móvil o cookie | 200: nuevo acceso y renovación del mismo canal; nunca extiende el máximo absoluto de 30 días |
| `POST /api/v1/auth/logout/` | WEB: cookie de refresh con CSRF (puede acompañarse de Bearer vencido); MOBILE: Bearer válido o refresh en cuerpo JSON | `{}` o `refresh_token` MOBILE (no se acepta cookie y cuerpo juntos ni canales cruzados) | 204, revoca esta sesión y limpia cookie web |
| `POST /api/v1/auth/logout-all/` | Bearer y reautenticación ≤5 min | `{}` | 204, revoca todas las sesiones de la cuenta |
| `GET /api/v1/auth/me/` | Bearer válido | Sin cuerpo | 200 perfil propio y vínculos activos/vigentes |
| `PATCH /api/v1/auth/me/` | Bearer válido; WEB/cookie requiere CSRF | `nombre`, `base_version` | 200 perfil/versionado; versión obsoleta devuelve 409 `VERSION_CONFLICT` |
| `POST /api/v1/auth/reauthenticate/` | Bearer válido; también cookie de refresh WEB vigente con CSRF, incluso con Bearer vencido de esa misma sesión | `password` | 200 `authenticated_at` y `valid_until` (5 min); no extiende sesión absoluta |
| `POST /api/v1/auth/activity/` | Bearer WEB, cookie de refresh actual de la misma sesión y CSRF | `{}` | 204, registra actividad explícita del usuario con hora del servidor; no desbloquea ni reautentica |

Antes del primer login WEB, el cliente debe hacer un GET a una página HTML servida por Django bajo el mismo origen que establece `csrftoken` (por ejemplo, una página Django que renderice `{% csrf_token %}` o use `ensure_csrf_cookie`). Después envía el valor de esa cookie en `X-CSRFToken` en el login y en cada escritura protegida por cookies. No se agrega una ruta de API para obtener CSRF.

### Reglas de sesión y credenciales

**Excepción para la demo:** configurar `CONTACT_VERIFICATION_REQUIRED=false` en el entorno
del backend mantiene el registro y permite entrar al portal sin solicitar códigos. La API
mantiene `phone_verified` y `email_verified` con sus valores reales y aplica contraseña,
CSRF, caducidad, inactividad y permisos por rancho. `GET/PATCH /auth/me/` expone el booleano
`contact_verification_required` para que la web respete el mismo modo, sin una variable Vite
adicional. Por omisión se conserva el flujo estricto; volver a `true` exige la verificación
también para sesiones existentes. Esta excepción del recorrido de demo no acredita la
aceptación de entrega/verificación de códigos de RF-01. Las invitaciones basadas en posesión
de un teléfono siguen requiriendo ese contacto verificado; declarar un número no vincula
la cuenta con invitaciones o ranchos ajenos.

En el despliegue de demo, agrega `CONTACT_VERIFICATION_REQUIRED=false` al archivo
`/opt/oviapp/.env.api` y recrea únicamente la API con la configuración existente:

```bash
cd /opt/oviapp
sudo docker compose -p oviapp-demo -f compose.aws.yaml -f compose.caddy.yaml -f compose.static.yaml up -d --no-deps --force-recreate api
```

Antes de activar el modo, despliega la versión nueva de OviAPI y el build nuevo de OviWeb.
Para comprobar el valor cargado sin mostrar secretos:

```bash
sudo docker exec oviapp-demo-api-1 python -c "import os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings'); from django.conf import settings; print(settings.CONTACT_VERIFICATION_REQUIRED)"
```

- El login normaliza teléfono o correo. Si la cuenta todavía no tiene ningún contacto verificado,
  permite iniciar sesión con cualquiera de sus contactos declarados (200), para que la persona pueda
  verificar el primero; el negocio permanece bloqueado hasta verificarlo (si varias cuentas activas
  comparten ese contacto sin verificar con contrase?as distintas, cada una entra con la suya; si
  tambi?n comparten la misma contrase?a, el login rechaza con 401 por ambig?edad). Si la cuenta ya
  verific? otro canal, intentar iniciar por el canal a?n no verificado devuelve 401. Cuenta inexistente,
  contraseña incorrecta o cuenta suspendida/cerrada/inactiva también reciben el mismo 401
  `AUTHENTICATION_REQUIRED` y `WWW-Authenticate: Bearer`.
- Access JWT usa `public_id` en `user_id`, `session_id`, `jti` y `token_type`; la API valida firma,
  expiración, cuenta y sesión en base de datos en cada solicitud. No confía en roles/permisos
  dentro del JWT. Las rutas del producto solo aceptan autenticación Ovi JWT: una cookie
  de sesión Django del administrador no concede acceso a la API ni evita su revocación.
- `SesionDispositivo.absolute_expires_at` es `started_at + 30 días` e inmutable. Cada renovación
  bloquea en PostgreSQL el token y la sesión, consume una sola vez el `jti` y registra el nuevo
  `jti` sin guardar credenciales en claro. Reutilizar un token consumido revoca toda la sesión
  con motivo `REFRESH_REUSE_DETECTED`; los registros consumidos se conservan hasta el límite
  absoluto. La revocación se comprueba en línea.
- WEB se bloquea al alcanzar 30 minutos sin actividad. Consultar, sondear y renovar no cambian
  el reloj de actividad. El portal envía `POST auth/activity/` solo ante interacción real
  (teclado, puntero o tacto), agrupando eventos; nunca desde un temporizador ni al recibir
  respuestas o hacer tareas de fondo. Se usa la hora del servidor, sin aceptar timestamps
  del cliente. La señal requiere Bearer, refresh vigente de la misma sesión y CSRF; no
  renueva tokens, no concede autenticación reciente y no desbloquea una sesión vencida.
  La aplicación del portal debe integrar esta señal al conectar las sesiones del producto;
  mientras no la envíe, la sesión exige reautenticación a los 30 minutos del último login
  o reautenticación. La señal autenticada es una declaración del cliente, no prueba física
  de presencia de una persona. Como antes,
  mientras está bloqueada solo se permite reautenticar o cerrar sesión. Una contraseña correcta
  reinicia actividad y concede una ventana de 5 minutos, sin ampliar la sesión absoluta.
- WEB recibe renovación únicamente en `ovi_refresh_token` (`HttpOnly`, `SameSite=Lax`, sin
  `Domain`, ruta `/api/v1/auth/`, `Secure` si `DEBUG=False`). Login WEB, cookie presente y las
  acciones WEB protegidas validan CSRF incluso si el cuerpo se etiqueta como MOBILE. Móvil
  recibe su renovación en JSON.
- `RegistroSeguridadSesion` conserva solo eventos, usuario/sesión opcionales, hora y huella HMAC
  del origen; no registra IP cruda, contraseñas, códigos ni tokens. Los adaptadores de
  `apps/accounts/session_adapters.py` derivan sesión y frescura desde el servidor. Como no hay MFA,
  password reciente no se presenta como TOTP y la política sensible de API-008 sigue denegando
  hasta que una implementación posterior verifique el factor independiente.

### Verificación

```powershell
docker compose exec api python manage.py makemigrations --check
docker compose exec api python manage.py migrate
docker compose exec api python manage.py check
docker compose exec api python manage.py test apps.accounts.test_sessions
```

`apps/accounts/test_sessions.py` comprueba login por teléfono/correo verificados, JWT de 15 minutos,
rotación y reutilización concurrente, expiración absoluta, cookies/CSRF, bloqueo web, reautenticación,
logout/logout-all, perfil versionado y adaptadores contra PostgreSQL. La suite completa se ejecuta
con `docker compose exec api python manage.py test`.

## API-055: auditoría inmutable

Implementa el historial de negocio de RF-19 y RNF-08 según DOC-003 §1.7.18: cada
cambio sensible y cada resolución deja un evento con actor, ámbito, versión,
motivo y tiempos, que los permisos de captura no pueden modificar. No incluye el
registro de seguridad (accesos y fallos), que es otro conjunto (DOC-003 §1.7.18).

### Qué se guarda

`apps.auditing.models.Auditoria`, una fila por evento:

| Dato | Campo | Regla |
|---|---|---|
| Recurso exacto | `resource_type`, `resource_id` | Nombre del modelo y UUID; un `Usuario` se identifica por `public_id`, nunca por la llave interna |
| Ámbito | `scope` | `ranch:<uuid>`, `association:<uuid>` o `account:<uuid>`, armado por el servidor a partir de un registro que existe |
| Acción | `action` | Del conjunto publicado `core.audit.ACCIONES` |
| Actor | `actor_type`, `actor`, `system_rule` | `USER` con un usuario real y sin regla, o `SYSTEM` sin usuario y con una regla declarada en `core.audit.REGLAS_SISTEMA` |
| Responsable del hecho | `responsable` | Solo si difiere de quien lo transcribe |
| Versiones | `before_version`, `after_version` | Un alta (`CREATE`, `BIRTH_CREATED`) no tiene versión anterior y sí resultante; una acción de cambio (`UPDATE`, `CORRECT`, `ANNUL`, `REVOKE`, `CLOSE`, `REOPEN`, `CANCEL`, `WITHDRAW`, `CHANGE_PERMISSIONS` y las de verificación) exige ambas; si hay ambas, la nueva es mayor |
| Cambios | `changes` | Lista `{field, before, after}` con la nulabilidad original, o `{field, changed: true, redacted: "SENSITIVE"}` para un campo sensible |
| Motivo | `reason` | Recortado, hasta 1,000 caracteres; obligatorio donde la regla lo exige (abajo) |
| Resolución causante | `resolution_id` | UUID sin llave foránea: el modelo de resoluciones aún no existe |
| Fecha y hora efectivas | `effective_date`, `effective_time` | Solo si se conocen; no se inventa una hora |
| Registro central | `recorded_at` | Lo fija la base en cada alta, aunque se envíe otro valor |
| Operación y petición | `operation`, `request_id` | Intención estable (ADR-005) y la petición HTTP que confirmó el acto |
| Compensación | `compensates` | Evento anterior del mismo recurso y ámbito que una corrección, reversión o anulación afecta; ambos se conservan y cada acto se compensa a lo sumo una vez |

Los datos de `BaseRegistro` de la fila (`created_by`, `created_by_type`,
`created_by_rule`, `updated_by`) repiten el actor de la auditoría. En las filas
de usuario `created_by_rule` queda vacío: la regla solo identifica a un actor de
sistema.

**Acciones que exigen motivo** (10 a 1,000 caracteres) cuando las hace una
persona: `CORRECT`, `ANNUL`, `RESOLVE`, `REVOKE`, `CLOSE`, `REOPEN`, `VALIDATE`,
`CANCEL`, `WITHDRAW` y `CHANGE_PERMISSIONS`; y toda compensación, también de una
regla de sistema. La base aplica la misma regla. Viene de CONTRATOS_API §1.6.2
(«Motivo»: correcciones, anulaciones, resoluciones y revocaciones), de las rutas
que lo piden (cierre, reapertura, validación, cancelaciones, salida de
afiliación, `PATCH R/members/{id}/permissions/`) y de REGLAS 3.4 y 7.2. Un
rechazo es un `RESOLVE` con su motivo (A-13).

- `CORRECT` es la corrección de un hecho confirmado; `UPDATE`, la edición
  ordinaria de un dato mutable, no exige motivo, aunque un servicio puede pedirlo
  con `exigir_motivo=True`.
- **Cambio de permisos.** `apps.accounts.access_policy.grant_vinculo_permissions`
  registra `CHANGE_PERMISSIONS` (no `UPDATE`) con motivo, versión y
  `access_revision` en el mismo bloque atómico. La concesión inicial queda como
  `GRANT`; la revocación como `REVOKE`. El endpoint público de permisos aún no está
  implementado.
- En una captura factual ordinaria (`CREATE`, `BIRTH_CREATED`, `PAYMENT`…) no se
  inventa un motivo: va vacío salvo que la persona haya escrito uno. Una regla de
  sistema se identifica por `system_rule` y no recibe texto inventado.

La base solo restringe la **forma** de la acción, no una lista cerrada: cada
módulo publicará acciones nuevas en `core.audit.ACCIONES`, y una lista cerrada en
una `CHECK` obligaría a una migración por cada una. Las que tienen reglas
propias (altas, cambios y motivo) sí están en la base.

### Secretos y binarios

`core.audit.es_campo_sensible(nombre)` decide qué campo es sensible. El nombre se
separa en palabras (por `_`, `-`, `.` y mayúsculas, sin acentos):

- **Siempre sensibles**, aunque formen parte de una palabra: `password`,
  `passwd`, `passphrase`, `passcode`, `contrasena`/`contraseña`, `secret`,
  `token`, `apikey`, `authorization`, `bearer`, `credential`/`credencial`,
  `cookie`, `signature`, `privatekey` (así `password1`, `newpassword`,
  `refreshToken`).
- **Sensibles como palabra completa**: `pwd`, `otp`, `totp`, `hotp`, `mfa`,
  `seed`, `salt`, `hash`, `digest`, `hmac`, `sha1`, `sha256`, `sha512`, `md5`,
  `jwt`, `cvv`, `cvc`, `firma`, `nonce`, `pem` (`mfa_seed`, `code_sha256`).
- **Sensibles solo con calificador de credencial**: `key`, `clave`, `llave`,
  `pin`, `nip`, `pass`, `refresh`, `code`, `codigo` cuentan si van solos o junto
  a `api`, `secret`, `private`, `access`/`acceso`, `signing`, `cifrado`,
  `verification`, `recovery`, `reset`, `auth`, `login`, `mfa`, `otp`, `session`,
  `s3`, `client`, `master` y equivalentes (`api_key`, `clave_s3`,
  `verification_code`). Así no se ocultan datos de negocio como `clave_upp`,
  `sort_key`, `breed_code` o `categoria_codigo`.
- **No sensibles** cuando la última palabra describe un metadato del secreto y no
  el secreto: `tokens_used`, `password_changed_at`, `token_type`,
  `refresh_interval`. Y palabras de negocio como `secretaria`.
- Ante la duda, el servicio declara sus campos con `sensibles=`.

La regla se aplica a los campos de primer nivel y, a cualquier profundidad, a las
llaves de objetos y listas (por ejemplo `Vinculo.permissions` o
`EventoReproductivo.data`): de un campo sensible se guarda
`{field, changed: true, redacted: "SENSITIVE"}` y de una llave anidada sensible,
`{"redacted": "SENSITIVE"}` en lugar de su valor; ni valores ni huella. Una
entrada ya redactada por `calcular_cambios(sensibles=…)` se acepta al registrar
aunque no se repita `sensibles`. Como red de seguridad, la base rechaza valores
bajo nombres inequívocos (`password`, `passphrase`, `api_key`, `bearer`,
`client_secret`, `access_token`, `refresh_token`…), también anidados.

Un binario se guarda como `{omitido: "BINARIO", tamano_bytes, huella}`; un texto
de más de 2,000 caracteres o un objeto o lista de más de 4,000 en JSON, a
cualquier profundidad, como `{omitido: "DEMASIADO_GRANDE", tamano_bytes,
huella}`. La huella es HMAC-SHA256 con una clave derivada de `DJANGO_SECRET_KEY`
(como las huellas de `accounts/services.py`): un código de 6 dígitos no se
recupera por fuerza bruta sin la clave. Cambiar la clave cambia las huellas
nuevas, no las guardadas. Toda la lista `changes` está acotada a 100 campos y
60,000 caracteres en el servicio y a 100,000 en la base. El motivo está acotado a
1,000. Fechas e instantes se guardan en ISO 8601 (instantes en UTC), decimales
como texto con su escala y UUID como texto.

### Cómo se escribe

Siempre con `core.audit.registrar_auditoria(...)`, en el **mismo bloque atómico**
que el hecho. Es la única vía del ORM: el modelo rechaza `save()` y
`save_base()`, y su queryset (también `_base_manager` y las variantes
asíncronas) rechaza `create()`, `get_or_create()`, `update_or_create()`,
`bulk_create()`, `bulk_update()`, `update()` y `delete()`.

- Fuera de `transaction.atomic()` es un error de programación
  (`AuditoriaFueraDeTransaccion`).
- Si la auditoría no puede guardarse, el servicio marca para revertirse el bloque
  atómico en curso, aunque quien llama capture la excepción. **Límite:**
  `set_rollback` solo alcanza el bloque más interno. Si quien llama envuelve solo
  la auditoría en un `atomic()` propio y captura el error, ese bloque interno se
  revierte y el exterior confirma el hecho sin rastro. Django no ofrece un gancho
  previo a la confirmación para impedirlo sin trucos frágiles, así que es una
  regla de uso, fijada con una prueba: el hecho y su auditoría van en el mismo
  bloque, como hace `update_versioned`.
- Con `operacion`, un segundo registro del mismo recurso y acción con el mismo
  contenido (sin contar `request_id`) devuelve el evento existente; con otro
  actor, versiones, cambios o motivo es una anomalía y se rechaza. La alta usa
  `INSERT … ON CONFLICT DO NOTHING`: si otra transacción ya insertó el mismo
  evento, se espera a que confirme y se reutiliza, sin `IntegrityError`.
- El ámbito se construye con `ambito_rancho`, `ambito_asociacion` o
  `ambito_cuenta` desde una instancia guardada o un UUID que existe.

Quién lo usa hoy:

- `apps.reproduction.services.create_birth_atomic`: `BIRTH_CREATED` con la operación, la fecha
  efectiva, el responsable si difiere del autor y, en `changes`, madre, fecha,
  tipo de registro, estado, gestación y crías. Guarda solo el motivo que mandó la
  persona (ya no «Registro de parto»). La hora efectiva, cuando se conoce, es el
  mismo instante con zona que quedó en el parto (ya validado por el servicio) y
  aparece también en `changes`; si no se conoce, queda ausente en los dos.
- `create_folio_for_stay`, `create_measurement` y `create_identifier`: un
  `CREATE` con los campos del alta, en su misma transacción.
- `apps.accounts.services`: el alta de la cuenta (estado, indicadores de verificado,
  versión y fecha del aviso) y cada verificación (el indicador y su instante),
  sin teléfono ni correo. Una confirmación retenida porque otra cuenta conserva
  el contacto deja `PHONE_VERIFICATION_WITHHELD` o `EMAIL_VERIFICATION_WITHHELD`
  en la cuenta que lo intentó, sin versiones ni cambios: la cuenta no cambió.
  Las acciones `*_VERIFICATION_REVOKED` y la regla
  `contacto_verificado_por_otra_cuenta` ya no las emite ningún servicio; siguen
  publicadas por los eventos que una base anterior pueda conservar.
- `core.versioning.update_versioned(..., auditoria=ContextoAuditoria(...))`:
  solo si hubo cambios efectivos, el evento con valores antes/después y
  versiones; además actualiza `updated_by` y `updated_at`. Sin contexto se
  comporta igual que antes. El contexto se valida al construirse y los cambios se
  calculan dentro del bloque protegido del servicio.

### Migración de filas previas

`core.0003_auditoria_inmutable` altera filas existentes solo en dos puntos, antes
de crear las restricciones:

1. **Regla del actor.** En las filas de sistema la regla pasa de
   `created_by_rule` a `system_rule`; en las de usuario `created_by_rule` queda
   vacío. Al revertir se restaura.
2. **Motivo.** Se le quitan los espacios en blanco de los extremos
   (`str.strip()`), porque los servicios anteriores lo guardaban sin recortar.
   Al revertir esos espacios **no** se restauran.

Las demás restricciones se revisaron contra todo lo que el código anterior podía
escribir (acciones, ámbitos, versiones y actor de `create_birth_atomic` y
`apps.accounts.services`) y lo admiten tal cual; la prueba de migración lo comprueba
con esas filas. «Registro de parto» se conserva en las filas antiguas.

### Qué impide modificarla y qué no

- **Base de datos.** Los disparadores rechazan todo `UPDATE` y `DELETE` de
  cualquier fila (SQLSTATE `42501`, mensaje `core_auditoria_inmutable`), también
  por SQL directo y en `INSERT … ON CONFLICT DO UPDATE`. Están en modo
  `ENABLE ALWAYS`: actúan también con `session_replication_role = replica`. Otro
  disparador fija `recorded_at` y exige que una compensación refiera al mismo
  recurso y ámbito. Las restricciones `CHECK` protegen el actor y `BaseRegistro`,
  las versiones, la forma de acción, ámbito, tipo y `changes`, el motivo
  recortado (sin ningún espacio en blanco de `[[:space:]]` en los extremos, no
  solo el espacio que quita `TRIM`) y obligatorio, el tamaño de `changes`, los
  valores bajo nombres de secreto y la versión fija; dos índices únicos, un
  evento por operación y una compensación por acto.
- **Aplicación.** Ver «Cómo se escribe»: el ORM no tiene vía de escritura fuera
  del servicio.
- **Referencias.** Todas las llaves de la tabla son `PROTECT` en Django y
  `NO ACTION` en PostgreSQL: borrar el usuario, la operación o el evento
  compensado falla y la auditoría queda intacta.
- **Rutas.** Ninguna ruta del producto crea, edita ni borra auditoría, ningún
  módulo del producto fuera del servicio escribe en ella, y el administrador de
  Django no la registra.

**Lo que no impide.** La revisión independiente de API-055 confirmó, con la cuenta
de desarrollo y de CI (superusuario y dueña de las tablas), que funcionan todas
estas vías; desde entonces solo el modo réplica dejó de servir:

| Vía | Qué exige |
|---|---|
| `ALTER TABLE core_auditoria DISABLE TRIGGER …` y luego `UPDATE`/`DELETE` | Ser dueño de la tabla |
| `DROP TRIGGER …` | Ser dueño de la tabla |
| `CREATE OR REPLACE FUNCTION core_auditoria_inmutable()` con un cuerpo vacío | Ser dueño de la función |
| `ALTER TABLE … DROP CONSTRAINT …` o `DROP TABLE` | Ser dueño de la tabla |
| `TRUNCATE core_auditoria` | Ser dueño o tener el privilegio `TRUNCATE` sobre ella |
| `TRUNCATE accounts_user CASCADE` (u otra tabla referenciada), que vacía también la auditoría | Ser dueño o tener `TRUNCATE` sobre la tabla y las alcanzadas por la cascada |
| `SET session_replication_role = replica` | Superusuario (o el permiso `SET` sobre ese parámetro, PostgreSQL 15+). Ya no desactiva estos disparadores (`ENABLE ALWAYS`), pero sí los de otras tablas |
| Cualquier otra cosa | Un superusuario puede todo lo anterior y más |

Ninguna de estas vías está al alcance de una cuenta que no sea dueña ni
superusuario y no tenga `TRUNCATE`. Conforme a DOC-003 §1.7.18 no se promete
inmutabilidad criptográfica ni frente a administradores de infraestructura. El
ensayo de concurrencia informa (sin fallar) con qué privilegios corre su cuenta.

**Pendiente de OPS**, para que la protección valga en el despliegue:

- Un rol de migración, dueño de las tablas y de las funciones, distinto del rol
  de ejecución con el que corre la API.
- El rol de ejecución sin ser superusuario, sin propiedad sobre `core_auditoria`
  ni sobre `core_auditoria_inmutable()` y `core_auditoria_alta()`, y sin
  `TRUNCATE` sobre ninguna tabla que referencie a `core_auditoria` o sea
  referenciada por ella (directa o en cascada: usuarios, operaciones y la propia
  auditoría).
- `manage.py migrate` con el rol de migración; la aplicación, con el de
  ejecución.

### Cómo se prueba

`apps/core/test_audit.py`, contra PostgreSQL: cada restricción y el disparador de
compensación provocados con SQL directo; inmutabilidad por todas las vías del
ORM (incluidos `_base_manager`, `save_base`, `acreate`,
`bulk_create(update_conflicts=True)`), por `UPDATE`, `DELETE` e
`INSERT … ON CONFLICT DO UPDATE` directos, en modo réplica y al borrar usuario u
operación referenciados, comparando la fila completa antes y después; criterio
de sensibles en los dos sentidos, secretos anidados, binarios, huella HMAC y
topes de tamaño; atomicidad (si falla la auditoría no queda el cambio, ni el
parto, ni la medición) y el límite del `atomic()` interno; idempotencia con
contenido distinto y un reintento simultáneo real (`TransactionTestCase`, dos
conexiones); ediciones simultáneas con hilos reales; migración con filas previas
(motivos con espacios, tabuladores y vacíos), su reversión y que `flush` siga
funcionando. El rastro de **corrección** (con su compensación y el rechazo de una
compensación ajena), **permiso** (concesión, cambio de permisos y revocación de
un `Vinculo`), **resolución** (aprobación con `resolution_id`, rechazo y
cancelación con motivo) y **anulación** (sin anular dos veces) se prueba con los
modelos reales, `update_versioned` y el servicio: esas pruebas ejercitan el
rastro, no los servicios de dominio, que no existen.

El ensayo de concurrencia agrega tres comprobaciones bajo el servidor real y un
informe de privilegios (ver `docs/VERIFICACIONES.md`).

### Límites y pendientes

- **Lectura.** `GET R/audit-events/` y `GET A/history/` no existen: exigen sesión
  (API-006) y permisos por ámbito y por campo (API-009). No se implementaron.
- **Servicios de dominio.** Concesión, cambio y revocación de permisos,
  solicitudes y resoluciones de corrección, cancelaciones y anulación de fichas o
  muertes son de otros issues. Cuando existan deben escribir su evento con este
  servicio y en su mismo bloque atómico; las acciones y su motivo ya están
  declarados.
- **Atomic interno.** Ver «Cómo se escribe»: es una regla de uso, no una garantía
  técnica.
- **OPS.** Ver «Pendiente de OPS» arriba.
- **Mantenimiento excepcional y disociación** (REGLAS 7.1): no hay vía para
  saltarse los disparadores. Retirar datos personales del historial requerirá un
  procedimiento propio, autorizado y con su propio rastro.
- `resolution_id` no tiene llave foránea hasta que exista el modelo de
  resoluciones.
- Espacios distintos de `[[:space:]]` (por ejemplo, el espacio duro U+00A0) los
  quita el servicio pero la `CHECK` de la base depende de la configuración de
  caracteres de PostgreSQL.

## API-020: evidencias privadas y archivos pendientes

Implementa la carga, la consulta y el acceso temporal a archivos de evidencia
([OviAPI #25](https://github.com/OviApp-UAG/OviAPI/issues/25); RF-05, RF-06, RF-07, RNF-02,
RNF-07; ADR-006 v1.0, DOC-002 §1.6.12, DOC-003 §1.7.6, REGLAS 3.5 y 6.2; A-12). Usa los
permisos por vínculo de API-009 y las fichas y partos de API-015 que ya están en `testing`.
El código vive en `apps/storage/`; los modelos conservan la etiqueta `core`.

Regla central: **el registro y su evidencia tienen identidades separadas**. Una foto que
falla no repite el alta ni cambia la ficha: el parto o la compra siguen siendo el mismo
registro, pendiente de evidencia, y al llegar la foto se completa ese mismo registro.

### Rutas

Todas exigen Bearer de API-006, usan el envoltorio común y rechazan campos, parámetros y
valores repetidos que no estén enumerados.

| Ruta bajo `/api/v1/` | Permiso | Entrada | Resultado |
|---|---|---|---|
| `POST files/` | El de adjuntar del propósito, sobre el rancho del registro | `multipart/form-data`: `file_id`, `operation_id`, `resource_id`, `purpose`, `sha256`, `file` | 201 con el Archivo `AVAILABLE` |
| `GET files/{file_id}/` | El de consulta del registro asociado, hoy | Sin filtros | 200 Archivo |
| `POST files/{file_id}/download/` | El de consulta del registro asociado, hoy | `{}` | 200 `url`, `expires_at`, `file_id`, `version`; `Cache-Control: no-store` |

Para sustituir evidencia directa, `POST files/` recibe un `file_id` nuevo y los tres campos
multipart `replaces_file_id`, `base_version` (versión del vínculo vigente) y `motivo`
(10 a 1,000 caracteres). Se necesita permiso de edición directa además del permiso de carga.
El archivo anterior y su vínculo histórico se conservan. El vínculo anterior se cierra cuando
los bytes del archivo nuevo y su asociación se han confirmado. Los partos protegidos por
afiliación requieren corrección institucional.

Archivo es el tipo de DOC-002 §1.6.2.F: `id`, `status` (`UPLOADING`, `AVAILABLE`, `REJECTED`),
`content_type`, `size_bytes`, `sha256` (huella del objeto almacenado, `null` mientras no hay
objeto confirmado) y `version`. La carga y la consulta no incluyen la clave del objeto, la
versión de S3 ni un enlace. La única salida que lleva la ubicación es la URL temporal de
`download`, que la contiene por construcción; por eso la clave no lleva el rancho ni datos del
cliente. La auditoría tampoco guarda la clave.

| `purpose` | `resource_id` | Adjuntar | Consultar | Efecto al quedar disponible |
|---|---|---|---|---|
| `BIRTH` | Parto | `birth.attach_evidence` | `birth.read` | Vínculo con el parto; la foto queda en las fichas de todas sus crías |
| `PURCHASE` | Animal | `animal.capture` | `animal.read` | Vínculo con el animal; resuelve su faltante `evidence_ids` |
| `ANIMAL` | Animal | `animal.capture` | `animal.read` | Igual que `PURCHASE` (foto de ficha) |

`PURCHASE` y `ANIMAL` resuelven el mismo faltante porque el alta de compra ya admite ambos
propósitos como evidencia (`apps/animals/registration.py`). Para un animal, el rancho es el
de su estancia más reciente no anulada: la evidencia nueva se adjunta donde está el animal.

El servidor obtiene el rancho del registro, nunca de la petición. Un `resource_id` de otro
rancho responde el mismo `404 NOT_FOUND` que uno que no existe, y lo mismo al consultar o
pedir el enlace de un `file_id` ajeno. Con vínculo vigente en el rancho pero sin el permiso,
la respuesta es `403 PERMISSION_DENIED` (ADR-002). Cargar con un `file_id` que ya existe con
otro contenido, registro o autor responde `409 IDEMPOTENCY_CONFLICT`, también si el archivo
es de otro rancho: ADR-006 pide ese código para «otra huella con el mismo identificador».

### Qué se valida

1. **Tamaño.** Hasta 5,000,000 bytes por imagen y 10,000,000 por PDF, inclusivos.
   Una petición mayor que el máximo de 10 MB más 64 KiB de margen del multipart se
   rechaza por su `Content-Length` antes de leer el cuerpo. `413 PAYLOAD_TOO_LARGE`.
2. **Huella.** El servidor calcula SHA-256 sobre los bytes recibidos y la compara con
   `sha256`. `400 VALIDATION_ERROR` en `sha256`.
3. **Tipo real.** Se admiten JPEG, PNG, WebP y PDF pasivo. El servidor identifica el
   formato por su contenido. Los formatos ajenos reciben `415 UNSUPPORTED_MEDIA_TYPE`.
4. **Lectura.** Pillow debe decodificar la imagen completa, solo con los decodificadores de
   esos tres formatos. Un PDF debe poder leerse y carecer de acciones, contenido activo
   o adjuntos. Un archivo ilegible recibe `400 VALIDATION_ERROR` en `file` (`INVALID_FORMAT`).
5. **Dimensiones.** El límite de píxeles de Pillow contra imágenes descomprimidas excesivas
   (`Image.MAX_IMAGE_PIXELS`) no se desactiva y se aplica de forma explícita, también en el
   tramo en que Pillow solo advierte. `400 VALIDATION_ERROR` en `file` (`OUT_OF_RANGE`).

Después la imagen se **reescribe** en su mismo formato: se aplica la orientación EXIF a los
píxeles y se guarda sin EXIF, GPS, XMP ni textos; solo se conservan el perfil de color y la
transparencia. Un JPEG se reescribe con sus mismas tablas de cuantización, para no inflarlo
(si el codificador no las acepta, con calidad 90).
De un JPEG de varias tomas o una imagen animada se conserva la imagen principal. Por eso hay
dos huellas: `input_sha256` (lo recibido) y `stored_sha256` (lo guardado, que es la `sha256`
de las respuestas). El límite de 5 MB se aplica a los bytes recibidos; el objeto reescrito
puede medir algo distinto.

Un rechazo por huella, tipo, lectura o dimensiones es **durable**: el archivo queda
`REJECTED` y la operación queda rechazada en el registro central con su código, mensaje e
incidencias; repetirla devuelve el mismo error, y otra operación sobre esa misma carga
recibe el mismo resultado y su propio acuse. Corregir los bytes exige otro `file_id` y otra
`operation_id`. No son rechazos: el 413 (se decide antes de registrar nada; el diagrama de
estados de DOC-003 solo lleva a `REJECTED` por tipo, contenido o huella) y un fallo del
servidor al procesar (falta de memoria o error al reescribir), que responde 500 sin
consumir la identidad.

### Cómo se guarda sin transacción común con S3

PostgreSQL y S3 no comparten transacción. `apps.storage.services.cargar_evidencia` separa
tres pasos:

1. **Carga en curso** (transacción corta): autoriza bajo bloqueo del rancho, consulta el
   registro central de operaciones (ADR-005) y crea el archivo `UPLOADING` con su clave
   `evidencias/{file_id}/{aleatorio}`, generada por el servidor.
2. **Bytes** (sin transacción abierta): los escribe con `If-None-Match: *` y
   `ChecksumSHA256`, de modo que S3 verifica la huella y nunca sobrescribe. Si la clave ya
   tenía bytes, los consulta, comprueba que provienen de la misma entrada y traen huella y
   versión, y los adopta; si no puede comprobarlos, no confirma (503).
3. **Confirmación** (una transacción): vuelve a autorizar, marca `AVAILABLE` con huella,
   tamaño y versión del objeto, crea el vínculo, actualiza las fichas, registra el acuse
   `FILE_UPLOAD` y escribe la auditoría (API-055): `CREATE` del archivo y `LINK_EVIDENCE` del
   parto y de cada ficha, con su cambio de `estado_registro` y de versión.

| Fallo | Qué queda | Qué hace el reintento |
|---|---|---|
| S3 no responde o no hay almacén configurado | Archivo `UPLOADING`, sin objeto; ficha intacta; `503` con `Retry-After` | Escribe y confirma |
| S3 guardó pero la respuesta se perdió | Archivo `UPLOADING`, objeto guardado; ficha intacta; `503` | Adopta el objeto sin reescribirlo y confirma |
| La base falla al confirmar | Lo mismo: la transacción del paso 3 se revierte entera | Igual |
| Dos envíos simultáneos de la misma carga | Un objeto, un archivo, un vínculo, un acuse | Todos reciben el mismo 201 |

La misma identidad y contenido con otra `operation_id` devuelve el mismo archivo sin crear
otro vínculo. El mismo `file_id` con otros bytes, otro registro, otro propósito u otra cuenta
es `409 IDEMPOTENCY_CONFLICT`, igual que una `operation_id` repetida con otro contenido.

### Qué pasa con la ficha

- **Parto.** Las crías sin evidencia nacen `EVIDENCE_PENDING` (o `PROVISIONAL` si además
  falta un dato). Al quedar disponible una foto `BIRTH`, cada cría `EVIDENCE_PENDING` pasa a
  `COMPLETE` y sube su `version`. No se crean partos, crías ni estancias.
- **Compra.** La ficha sin foto es `PROVISIONAL` con un faltante `evidence_ids`. Al quedar
  disponible una foto `PURCHASE` o `ANIMAL`, ese faltante se resuelve; la ficha pasa a
  `COMPLETE` solo si no queda otro faltante pendiente.
- Nunca se fuerza `COMPLETE`: una ficha provisional por otra causa sigue provisional aunque
  reciba la foto, y una foto de ficha (`ANIMAL`) no sustituye la evidencia del parto.
- `evidence_ids` de las altas existentes (`apps.core.domain.evidence_for`) ahora exige
  archivos `AVAILABLE` del mismo rancho y propósito; antes buscaba un estado `CONFIRMED` que
  ningún servicio producía.

### Acceso y enlaces temporales

Cada consulta y cada enlace vuelven a evaluar, con `evaluate_access` de API-009, el permiso
**actual** del actor sobre el rancho donde el registro quedó respaldado, y comprueban que el
registro siga siendo de ese rancho: el parto ocurrió ahí, o el animal conserva ahí una
estancia no anulada (la misma regla con que se consulta su ficha). Una cuenta cuyo vínculo
con el rancho se retiró deja de obtener enlaces. Una carga sin vínculo de evidencia durable
(`UPLOADING` o `REJECTED`) solo la ve su autor, y pedir su enlace responde
`409 STATE_CONFLICT`. Un registro anulado conserva su evidencia consultable.

El enlace es una URL prefirmada de S3 (SigV4) de solo lectura, con el `VersionId` del objeto
confirmado y vigencia de `EVIDENCE_URL_TTL_SECONDS`, que no puede superar 300: el servidor
no arranca con un valor mayor y el almacén vuelve a acotarlo al firmar. `expires_at` se
calcula antes de firmar. Con las credenciales temporales de un rol, el enlace puede vencer
antes si vence la sesión del rol; nunca dura más de lo configurado. Un enlace ya emitido
funciona hasta vencer aunque después se retire el permiso (ADR-006 no promete revocación
instantánea). El enlace no se guarda ni se escribe en registros.

### Base de datos

Migración `core.0013_evidencias_privadas`:

- `EvidenceFile` («Archivo»): huellas de entrada y almacenada, versión del objeto, huella de
  la carga, confirmación y motivo de rechazo; estados de DOC-002; clave única.
- `EvidenceLink` («VinculoEvidencia»): un archivo, un propósito y **exactamente un** destino
  con llave foránea (`animal` o `birth`), más los campos de sustitución de DOC-003 §1.7.6.
- Disparador `core_evidencefile_inmutable`, activo también en modo réplica: la identidad de
  la carga y la clave del objeto no cambian nunca; un archivo `AVAILABLE` o `REJECTED` no
  cambia de estado, tipo, tamaño ni huellas; un archivo `AVAILABLE` no se borra.
- Filas previas: ningún servicio anterior creaba archivos. Si existieran, `PENDING` pasa a
  `UPLOADING` y `CONFIRMED` a `AVAILABLE`.

`testing` terminaba en `0012` al preparar esta rama. API-013 y API-021 también agregan una
migración `0013`: la que se integre después debe renumerarse y apuntar su dependencia a la
anterior.

### Configuración

| Variable | Valor |
|---|---|
| `EVIDENCE_STORAGE_BACKEND` | Vacío: sin almacén, `files/` responde 503 y ninguna ficha cambia. `apps.storage.backends.AlmacenS3` para S3 |
| `EVIDENCE_S3_BUCKET`, `EVIDENCE_S3_REGION` | Bucket privado y su región; ambos obligatorios con `AlmacenS3` (sin región no se firma) |
| `EVIDENCE_S3_ENDPOINT_URL` | Solo para un servicio compatible con S3 en desarrollo |
| `EVIDENCE_URL_TTL_SECONDS` | 1 a 300; por omisión 300 |

Las credenciales de AWS no se declaran en `.env.example` ni en el repositorio: boto3 usa el
rol de la instancia o las variables estándar de AWS del proceso. El bucket debe tener
**versionado** (sin `VersionId` la carga no se confirma) y **bloqueo de acceso público**. El
rol necesita `s3:PutObject`, `s3:GetObject` y `s3:GetObjectVersion` sobre los objetos; no
necesita listar el bucket. Crear el bucket, su política y el rol es tarea de OPS y no se hizo
ni se probó aquí.
`apps.storage.almacen_memoria.AlmacenMemoria` existe solo para las pruebas y no puede
elegirse por configuración. Dependencias nuevas: Pillow y boto3.

### Cómo se prueba

```powershell
python manage.py test apps.storage
```

`apps/storage/test_evidencias.py` usa PostgreSQL, las vistas reales y sesiones JWT de
API-006. Cubre A-12 para parto y compra (foto fallida, respuesta perdida, fallo de la base
al confirmar, reintento sin duplicar), el límite exacto de bytes, tipo falso, contenido
ilegible, huella incorrecta, dimensiones excesivas, ubicación eliminada, fallo técnico que
no consume la identidad, identidad repetida con otro contenido, envíos simultáneos (la misma
carga y fotos distintas del mismo parto), otro rancho, traslado y anulación de la estancia,
permiso insuficiente y retirado, enlace de 300 segundos con versión fijada, restricciones y
disparador, y la configuración. `AlmacenS3` se
comprueba contra el modelo de servicio de botocore (parámetros de `put_object` y
`head_object`, errores y URL firmada), sin red.

### Límites y pendientes

- **No se probó contra un bucket real.** No hay bucket ni credenciales en este entorno. La
  escritura condicional, la huella que devuelve `head_object` y la descarga con el enlace
  quedan por comprobar en AWS (o en un servicio compatible) antes de aceptar información real.
- **Propósitos.** Solo `BIRTH`, `PURCHASE` y `ANIMAL`. Corrección, filiación, evaluación
  clínica y foto comercial no tienen todavía destino tipado: sus altas siguen aceptando
  `evidence_ids` de archivos disponibles, pero no hay cómo subir un archivo con ese propósito.
- **«Acuse propio».** `resource_id` admite también el `operation_id` del alta propia de parto
  o compra aplicada. El archivo se vincula al registro de ese acuse con los permisos actuales.
  Las capturas sin registro aplicado y las entregas históricas requieren su flujo específico.
- **Evidencia tras un traslado.** El archivo pertenece al rancho donde se cargó. Si el
  animal se traslada, el rancho de origen conserva la consulta mientras exista su estancia y
  el rancho destino **no** ve la evidencia cargada en el origen. Decidir si la evidencia de
  ficha viaja con el animal corresponde al contrato de transferencias (RF-16).
- **`evidence_ids` en las altas.** Las altas de otros módulos que reciben `evidence_ids`
  (compra, filiación, sanidad) guardan la relación en su campo `evidence` y **no** crean
  `EvidenceLink`; además permiten reutilizar un archivo disponible del mismo rancho y
  propósito en otro registro. Llevar esas relaciones al vínculo tipado es trabajo de cada
  módulo. La consulta y el enlace solo consideran los vínculos tipados.
- **Limpieza de huérfanos.** `manage.py purge_evidence_orphans` revisa cargas sin vínculo ni
  actividad durante más de 24 horas. Su programación y sus permisos en S3 requieren
  validación operativa.
- **Ficha.** `GET animals/{id}/` muestra `estado_registro`, pero no `evidence_ids` ni
  `faltantes`; exponerlos corresponde a la proyección de animales. Tampoco se implementaron
  la lista de pendientes, el recordatorio del día siguiente ni la escalación a 7 días (REGLAS 3.5).
- **Análisis de contenido.** Decodificar y reescribir la imagen no es un antimalware.
- **Concurrencia bajo `gthread`.** Los envíos simultáneos se probaron con hilos y conexiones
  reales en `TransactionTestCase`, no dentro de `tools/ensayo_concurrencia.py`.

## API-038: configurar y confirmar destetes parciales/totales

Agrega la referencia de destete versionada por rancho, su vista previa y aplicación, la
consulta de destetes y la confirmación de destete con sus validaciones
([OviAPI #50](https://github.com/OviApp-UAG/OviAPI/issues/50); RF-08, RF-11, RF-15; REGLAS
5.3 y 6.4; DOC-002 §1.6.7; A-16; ADR-004, ADR-005 y ADR-008). El código vive en
`apps/animals/weaning_config.py`, los modelos en `apps/animals/weaning_config_models.py`
(migración `core.0027_weaning_reference_config`) y las pruebas en
`apps/animals/test_destete_config.py`.

La captura `POST ranches/{ranch_id}/weanings/` ya estaba en `testing`
(`apps/animals/weaning.py`, de otra entrega) y **no se modificó**: la ruta apunta ahora a una
vista que hereda su `post` tal cual y solo agrega el `GET`. La confirmación con las reglas de
API-038 (`confirm_weaning`) queda lista con la misma firma que `create_weaning`; conectarla a
esa ruta y al despachador offline está en «Límites y pendientes».

### Rutas

| Ruta bajo `/api/v1/` | Concesión | Entrada o filtros | Resultado |
|---|---|---|---|
| GET `ranches/{ranch_id}/weaning-settings/` | `ranch.read` | — | 200 referencia vigente (`dias_referencia`, `version`, `vigente_desde`, `motivo`, `inicial`) e `historial` |
| POST `ranches/{ranch_id}/weaning-settings/previews/` | `ranch.manage` (`weaning.configure`) | `operation_id!`, `dias_referencia!` (entero ≥ 1), `aplicar_existentes!` (booleano), `motivo!` (10–1,000) | 201 vista previa con `id`, `version`, `configuracion_base` y `crias` afectadas; no cambia fechas |
| POST `ranches/{ranch_id}/weaning-settings/apply/` | `ranch.manage` (`weaning.configure`) | `operation_id!`, `preview_id!`, `preview_version!` | 200 configuración nueva, vista previa `APPLIED` y `crias_actualizadas`; no toca destetes hechos |
| GET `ranches/{ranch_id}/weanings/` | `animal.read` (sección `INVENTORY`); el peso exige además `measurement.read` | `animal_id?`, `fecha_desde?`, `fecha_hasta?`, `ordering?` (`created_at`), `page?`, `page_size?` | 200 lista Evento de destete paginada |
| POST `ranches/{ranch_id}/weanings/` | La de `apps/animals/weaning.py`, sin cambios | Sin cambios (tampoco admite parámetros de consulta) | Sin cambios |

### Referencia de destete (REGLAS 6.4)

- **Inicial de 75 días.** Es la versión 1 de cada rancho y no se guarda: `GET` la calcula,
  así la consulta no escribe (ADR-008). Su `vigente_desde` es la fecha local de alta del
  rancho y su `motivo` es `null`.
- **Versionada.** Aplicar una vista previa crea la versión siguiente con su motivo; las
  anteriores no cambian y aparecen en `historial`.
- **Nacimientos futuros por defecto.** Una cría usa la versión vigente en su fecha de
  nacimiento (`vigente_desde` es el día local en que se aplicó el cambio). Las crías ya
  registradas que esa regla alcanzaría (nacidas ese mismo día) conservan su referencia
  anterior si no se confirmó aplicarla a existentes.
- **Existentes solo por confirmación.** `aplicar_existentes: true` en la vista previa lista
  las crías lactantes activas con su fecha prevista actual y la nueva; al aplicar quedan con
  la versión nueva. Con `false` se listan igual, con `se_actualiza: false`, y no cambian.
- **Revalidación al aplicar.** 409 `VERSION_CONFLICT` si `preview_version` no es la vigente
  (al aplicarse, la vista previa pasa a la versión 2, así que reenviar la versión 1 da este
  código) o si la configuración cambió desde la vista previa; 409 `STATE_CONFLICT` si la vista
  previa ya está `APPLIED` o, con `aplicar_existentes`, si cambió el conjunto de crías o la
  versión de alguna (nació, se destetó, murió o se editó otra): hay que pedir otra vista previa.
- **Cualquier número de días ≥ 1.** El contrato no da un máximo; solo se rechaza (400) un valor
  cuya fecha prevista no sea representable. Una vista previa con los mismos días que la vigente
  se admite: sirve para confirmar la referencia vigente a crías que conservan una anterior.
- **Crías existentes** son las que tienen nacimiento vivo registrado y vigente, fecha de
  nacimiento, estancia abierta en el rancho, inventario activo y ningún destete en ninguna
  estancia (también uno hecho en otro rancho antes de una transferencia). No entran las
  destetadas, muertas, vendidas, extraviadas, en otro rancho, mortinatas, las de un parto
  anulado ni las compradas.
- La fecha prevista es informativa: no cambia etapas ni registra destetes. Una vista previa
  de otro rancho responde 404, igual que una inexistente. Repetir la misma petición con el
  mismo `operation_id` devuelve el mismo resultado sin crear otra versión (ADR-005).

### Confirmación de destete (`confirm_weaning`)

Recibe lo mismo que `POST weanings/` (`WeaningInput`). Con el animal bloqueado y la
autorización repetida dentro de la transacción (ADR-004), rechaza antes de registrar:

- cría sin nacimiento vivo registrado (precondición «cría conocida» de RF-11): 409;
- `fecha_efectiva` futura u anterior al nacimiento de la cría: 400 (404 si en esa fecha la cría
  aún no tenía estancia en el rancho, igual que responde la captura existente);
- cría que no estaba activa en esa fecha (muerta, extraviada o fuera del rancho): 409 o 404;
- cría que ya tiene un destete, **aunque sea con otra fecha**: 409; repetir no desteta dos veces;
- versión desactualizada: 409; cría de otro rancho: 404.

Abre su propia transacción: si una cría falla no se registra ninguna, aunque quien la llame no
esté dentro de `write_operation` (sin estado a medias). Después delega el registro en
`create_weaning` (hecho `WEANING`, peso como `Medicion`, corral destino) y guarda un
`WeaningDetail` por cría: peso medido, corral declarado, versión de referencia y fecha
prevista. La respuesta agrega `crias_destetadas` (con `fecha_prevista` y `diferencia_dias`
frente a la fecha real) y `madres` (solo las que tienen estancia en el rancho) con su
`lactancia` al día de hoy, calculada por la
proyección existente: `NURSING` mientras quede una cría activa lactante, `ENDED_BY_WEANING`
al destetar las activas y `NO_ACTIVE_OFFSPRING_REVIEW` si todas murieron sin destete.

### Consulta de destetes

Cada evento trae `id`, `version`, `tipo` (`WEANING`), `animal_id`, `fecha_efectiva`,
`hora_efectiva`, `responsable_id`, `actor_id`, `lote_id`, `detalle_registrado`,
`fecha_prevista`, `referencia`, `created_at` y `updated_at`; los campos de la entrada usan sus
mismos nombres: `corral_id` cuando se declaró y, solo con `measurement.read`, `peso_kg` y
`sin_peso_motivo`. Los destetes capturados por la ruta existente o por el despachador offline
no tienen detalle (`detalle_registrado: false`): la fecha prevista se calcula con su
referencia; el peso se muestra solo si su medición se identifica sin duda (misma estancia,
fecha, responsable, autor y transacción, sin captura de peso propia); si se declaró la falta
de medición, `peso_kg` es `null`; si no, se omite. El corral destino no se guardó y se omite
(no se deduce del corral actual). Un animal de otro rancho da una
lista vacía, igual que uno inexistente; `fecha_desde` posterior a `fecha_hasta`, un parámetro
desconocido, repetido o vacío dan 400. No escribe nada.

### Cómo se prueba

```powershell
python manage.py test apps.animals.test_destete_config
```

25 pruebas contra PostgreSQL con las vistas reales y sesiones de API-006 (A-16 parcial y
total, todas muertas, fechas, salida, doble destete, lote inválido y reversión, idempotencia
de vista previa, aplicación y confirmación, revalidación con sus códigos, concesión y ámbito,
consulta sin escritura y destete por la ruta existente).

### Límites y pendientes

- **Conexión de `confirm_weaning`.** `POST weanings/` y `WEANING_CREATE` del despachador
  offline (`apps/synchronization/dispatch.py`) siguen llamando a `create_weaning`, que acepta
  un segundo destete con fecha anterior al primero, una fecha anterior al nacimiento y
  animales sin nacimiento registrado, y no guarda el detalle. Para usar las reglas de API-038
  basta con llamar a `confirm_weaning` en lugar de `create_weaning` en esos dos puntos (misma
  firma). No se cambió por ser código de otra entrega.
- **Concesiones.** El catálogo de permisos no tiene `weaning.configure` ni `weaning.capture`;
  se usan `ranch.manage` (solo perfiles de dueño) y `animal.capture`. Un «encargado» con
  perfil de trabajador no puede configurar hasta que exista una concesión propia.
- **Avisos de destete.** `GET alerts/?tipo=WEANING` sigue devolviendo una lista vacía;
  `expected_weaning` queda como pieza pública para los avisos de 7 días antes, en la fecha y
  pendiente (REGLAS 6.4), que son de otra entrega.
- **Hito de peso al destete.** El `WeaningDetail` enlaza la medición del destete; la
  selección de hitos de API-037 (aún sin integrar) puede usarlo para el hito `DESTETE`.
- **Revisión nutricional pendiente.** Si falta una dieta validada para la nueva etapa
  (REGLAS 6.4) no se marca aquí; corresponde a nutrición.
- **«Futuros» desde el día de aplicación.** `vigente_desde` es el día local en que se aplica;
  un parto de ese día capturado después usa la referencia nueva y uno capturado antes conserva
  la anterior. Si se prefiere el día siguiente, es un cambio de una línea.
- **`version` en `weaning-settings/`** es el número de versión de la referencia (1 = inicial),
  como pide DOC-002 («`dias_referencia`, versión y fecha»).

## Estructura

```text
config/                     Configuración, rutas, WSGI y ASGI
apps/
  accounts/                 Usuarios, registro y verificación de contactos
  associations/             Asociaciones y afiliaciones
  ranches/                  Ranchos, vínculos e invitaciones de codueños
  animals/                  Inventario, folios, mediciones y estancias
  reproduction/             Gestación, parto y crías
  health/, nutrition/       Paquetes reservados para sanidad y nutrición
  finances/                 Paquete reservado para finanzas
  reports/                  Exportación XLSX autorizada (API-053)
  synchronization/          Operaciones e idempotencia
  auditing/                 Eventos y escritura de auditoría
  storage/                  Evidencias privadas: carga, consulta y enlaces temporales
  core/                     Infraestructura HTTP, migraciones y registro de modelos
.env.example       Plantilla de configuración local
requirements.in    Dependencias directas y rangos compatibles
requirements.txt   Versiones resueltas para instalación reproducible
compose.yaml       API y DB para desarrollo local
Dockerfile         Imagen Python con Gunicorn disponible
manage.py          Comandos de Django
tools/             verificar.py (una sola orden) y ensayo_concurrencia.py
ensayo/            App solo de ensayo: rutas /api/ensayo/, base sintética y
                   canarios. No se instala con config.settings
config/settings_ensayo.py  Configuración del ensayo; exige OVIAPI_ENSAYO=1 y
                   una base terminada en _ensayo
docs/              VERIFICACIONES.md y evidencia conservada
.github/workflows/ Verificación automática en cada Pull Request
```

Django conserva las etiquetas `accounts` y `core` de las migraciones, permisos y
tablas existentes. Los módulos de dominio importan los modelos desde su paquete
y `apps.core.models` conserva el registro compartido. Los paquetes reservados
marcan dónde irá el código que se implemente en sus respectivas entregas.

El modelo `accounts.User` se configura desde la primera migración para permitir su evolución sin sustituir después el usuario de Django. Referencia: [usuario propio al iniciar un proyecto](https://docs.djangoproject.com/en/5.2/topics/auth/customizing/#using-a-custom-user-model-when-starting-a-project).

## Integración y límites

El flujo de alta de ranchos independientes y administración de codueños se
describe en [API-011](docs/VERIFICACIONES.md#api-011--ranchos-independientes-y-codueños).

### API-009: perfiles versionados y permisos por ámbito

La política de dominio vive en `apps/accounts/access_policy.py` y reutiliza los
modelos registrados con la etiqueta histórica `core` desde `apps.core.models`.
`evaluate_access` aplica denegación por defecto y la intersección del perfil
versionado, las concesiones del vínculo y su vigencia; también comprueba ámbito,
afiliación, acreditación y el corte/estado de una captura offline. Las mutaciones
`grant_vinculo_permissions` y `revoke_vinculo` vuelven a validar al actor y sus
vínculos bajo bloqueo ordenado, aumentan `version`/`access_revision` y escriben
la auditoría en la misma transacción.

No se agregan rutas HTTP en API-009. API-010 conecta la ruta de revocación que
ya existe en API-011 con sus sesiones y permisos efectivos, conservando la
identidad de operación/idempotencia y una sola auditoría por acto. Las pruebas específicas están en
`apps/accounts/test_access_policy.py` y usan PostgreSQL.

### API-010 · Retiro de vínculos y estado de cuenta

El servicio interno `apps.accounts.account_lifecycle.revoke_ranch_link` bloquea el
rancho en PostgreSQL y revalida la membresía y el permiso del actor antes de
retirar el vínculo. Solo el dueño oficial puede retirar a un codueño, con MFA y
autenticación reciente según API-008. El dueño oficial, los demás vínculos y la
autoría previa se conservan.

El cambio y el evento `REVOKE` de API-055 se guardan en la misma transacción.
El evento registra el ámbito del rancho, el vínculo, el actor, el motivo, las
versiones y los cambios de estado, vigencia y revisión. Su instante efectivo
coincide con el corte del vínculo. Si falla la auditoría, se revierte el cambio.

El backend de Django comprueba el estado de cuenta al iniciar sesión y recuperar
una sesión. Las sesiones Django emitidas con la ruta anterior del backend
requieren iniciar sesión de nuevo. Los autenticadores JWT de API-006 conservan
sus comprobaciones de cuenta y sesión.

`RanchRevocationContext` liga la cuenta pública y la sesión real de API-006 con
la política sensible de API-008 y los permisos de API-009. La ruta existente
`POST /api/v1/ranches/{ranch_id}/members/{member_id}/revoke/` admite retirar un
trabajador con `vinculo.manage_workers`, un veterinario con `vinculo.manage_vets`
y un codueño con `vinculo.revoke_co_owner`. La política usa el perfil actual del
miembro en la base; el cliente no envía ni acredita permisos o factores MFA.

La entrada conserva `operation_id`, `base_version` y `motivo`. Un reintento
idéntico devuelve el acuse original; contenido distinto con el mismo ID o una
versión obsoleta produce 409. La revocación, el acuse y la auditoría referida a
esa operación se confirman juntos; si falla alguno se revierten los tres.

La reautenticación con contraseña no equivale a MFA. Como el prototipo todavía
no emite evidencia TOTP real, retirar un codueño por HTTP responde 403 incluso
para el dueño oficial con contraseña reciente; no se habilita una omisión. El
retiro ordinario de trabajadores/veterinarios usa sus permisos específicos.
El modo demo sin verificación de contactos no altera estas comprobaciones.

Siguen pendientes los flujos de suspensión y cierre globales, continuidad del
último dueño, privacidad y la recepción histórica/purga offline de A-22/A-23.

Las pruebas de integración de API-010 están en
`apps/accounts/test_account_lifecycle.py` y `apps/accounts/test_revocation_integration.py`.
Requieren PostgreSQL y comprueban JWT reales, aislamiento, revocación de sesión,
inactividad, control de versión, rollback y reintentos concurrentes entre conexiones.

API-010 sigue siendo una implementación parcial. El issue #14 permanece abierto.

**Validación local en PostgreSQL 18.7, en una rama aislada de Neon**

- API-010: 10 pruebas aprobadas, 0 fallidas y 0 omitidas (42.598 s).
  Pasaron las tres pruebas deterministas de concurrencia y la de rollback de
  auditoría.
- Suite completa de Django: 577 pruebas contabilizadas, 575 aprobadas,
  0 fallidas y 2 omitidas (1823.991 s). Resultado `OK (skipped=2)`.
  El resumen de la corrida no identifica las pruebas omitidas.
- Versionado: `PostgreSQLVersionTests` se ejecutó por separado con
  `OVIAPI_RUN_POSTGRES_VERSION_TESTS=1`. Pasaron
  `test_no_effective_change_keeps_version` y
  `test_only_one_concurrent_write_commits`, sin omisiones (10.833 s).
- Migraciones: todas se aplicaron correctamente.
  `manage.py makemigrations --check --dry-run` devolvió `No changes detected`.
  `manage.py check` pasó.
- Ensayo compartido en modo `hilos`: código de salida 0, 24 comprobaciones
  aprobadas, 3 sin ejecutar en este modo, 17 pendientes y 1 informativa.
  Pasaron las comprobaciones de partos, folios, idempotencia, auditoría,
  rollback y conflictos de versión. La validación multiproceso con Gunicorn
  `gthread` sigue pendiente de GitHub Actions.

### API-027 · Posibles duplicados de parto

[OviAPI #57](https://github.com/OviApp-UAG/OviAPI/issues/57) aplica REGLAS 3.5
(RF-06, RF-16, RF-19, RNF-07; escenario A-11): dos teléfonos sin red pueden
guardar el mismo parto con operaciones distintas. El primero que llega se
conserva; el segundo queda en revisión con su contenido, sin crías en el
inventario, hasta que lo decide quien tiene autoridad.

**Detección** (`apps.reproduction.duplicates.find_first`, dentro de
`POST ranches/{ranch_id}/births/`, con el rancho bloqueado):

- Otra operación de la misma madre y rancho con la **misma gestación** es un
  posible duplicado aunque diga otra fecha. Antes respondía `409 STATE_CONFLICT`.
- Sin gestación, o si ningún envío anterior usó esa gestación, se compara la
  **fecha efectiva**: una hembra no pare dos veces el mismo día.
- El primer envío es el parto guardado más antiguo que coincide. Si todavía no
  hay parto (rancho afiliado sin gestación o fuera del mes: las dos capturas
  esperan a la asociación), el primer envío es la captura en revisión más antigua.
- Un parto anulado no cuenta. Folios, horas y evidencia no deciden: se muestran
  a quien revisa.
- La respuesta sigue siendo `202` con `status: UNDER_REVIEW` y
  `motivo_revision: POSSIBLE_DUPLICATE`. Cambio respecto de `testing`: en un
  rancho afiliado el posible duplicado tiene prioridad sobre
  `INSTITUTIONAL_REVIEW`; la necesidad institucional se guarda aparte
  (`revision_institucional`) y no se pierde.

**Rutas** (DOC-002 §1.6.6), bajo `/api/v1/`:

| Ruta | Comportamiento |
|---|---|
| GET `ranches/{ranch_id}/duplicate-reviews/` | Capturas que coinciden con un envío anterior. Filtro `status`: `UNDER_REVIEW`, `LINKED_DUPLICATE` o `ADMITTED_DISTINCT`; paginación y `ordering` (`created_at`) de ADR-003. No escribe nada |
| POST `ranches/{ranch_id}/duplicate-reviews/{id}/resolve/` | `operation_id`, `base_version` (la de la revisión, DOC-002 §1.6.1), `decision` (`LINK_DUPLICATE` o `ADMIT_DISTINCT`), `first_resource_version` (la del primer envío) y `motivo` (10 a 1,000 caracteres). Responde 200 con la revisión resuelta |
| GET `associations/{association_id}/duplicate-reviews/` | Bandeja paginada para revisores institucionales. Admite `status` y `ranch_id`. Devuelve `association_id`, `ranch_name`, `madre_folio` y los nombres de quienes capturaron o resolvieron en el ámbito vigente |
| POST `associations/{association_id}/ranches/{ranch_id}/duplicate-reviews/{id}/resolve/` | Mismo cuerpo de resolución. Comprueba la afiliación vigente del rancho con la asociación de la ruta dentro de la transacción |
| POST `associations/{association_id}/ranches/{ranch_id}/correction-requests/{id}/resolve/` | Mismo cuerpo de resolución de correcciones por rancho. Comprueba la afiliación vigente con la asociación de la ruta antes de aplicar o devolver una resolución repetida |
| GET `associations/{association_id}/birth-reviews/` | Bandeja paginada de capturas pendientes de revisión institucional de los ranchos asignados. Incluye `madre_folio` y `captura.actor_name` para identificar el parto |
| POST `associations/{association_id}/ranches/{ranch_id}/birth-reviews/{id}/resolve/` | Resolución de captura institucional con motivo y versión, bajo la afiliación vigente indicada en la ruta |

Cada revisión trae lo que RF-19 pide ver: `captura` (la propuesta: fecha,
instante, gestación, responsable, evidencias y crías con folio, sexo, condición,
raza, color y peso), `primer_envio` (`tipo: BIRTH` con sus crías guardadas, o
`tipo: REVIEW`), `coincidencia` (`PREGNANCY` o `MOTHER_DATE`), el instante de
registro de ambos (`created_at`), `resolucion` (decisión, motivo, quién, cuándo
y versión revisada) y `captura.receipt`, el acuse vigente de la captura con la
forma de ADR-005 (`operation_id`, `status`, `received_at`, `resource_id`,
`resource_version` y, si se rechazó, `error`).

**Quién resuelve** (`duplicates.authorize`, dentro de la transacción y con el
rancho bloqueado; ADR-004):

- Rancho afiliado (afiliación `ACTIVE` o `WITHDRAWAL_PENDING`): quien tiene
  `correction.resolve` por la asociación, nunca quien hizo la captura. El dueño
  recibe 403; otra asociación, 404.
- Rancho independiente: un dueño (perfil `OWNER`) con `animal.edit_direct`. Un
  trabajador recibe 403.
- Cuenta la afiliación del día en que se resuelve.

**Qué hace cada decisión.** Todo ocurre en una transacción: decisión, alta (si
la hay), acuse de la captura, operación de quien resuelve y auditoría `RESOLVE`
con su motivo. Si algo falla, no queda nada.

| Decisión | Efecto | Captura | Repetir el `POST births/` original |
|---|---|---|---|
| `LINK_DUPLICATE` | La captura queda enlazada al primer envío. No se crea ni se borra nada; el primer parto conserva su versión | `REJECTED`; el acuse apunta al primer parto | `400 VALIDATION_ERROR` con la incidencia `ALREADY_EXISTS` |
| `ADMIT_DISTINCT` | Se guarda el parto de la captura, con sus crías, por el mismo paso que la ruta (`births.register_birth`). El autor del parto es quien lo capturó; la decisión es de quien resolvió | `CONFIRMED`, o `EVIDENCE_PENDING` si falta la foto; el acuse apunta al parto nuevo | `201` con el parto guardado, sin otra alta |
| `ADMIT_DISTINCT` cuando además falta la revisión institucional | No se crea el parto: decidir sobre duplicidad no aprueba la excepción de 3.2/3.3. La captura pasa a `motivo_revision: INSTITUTIONAL_REVIEW` | Sigue `UNDER_REVIEW` | `202` con el motivo actualizado |

Errores: `409 VERSION_CONFLICT` si la revisión o el primer envío ya no tienen
la versión enviada; `409 STATE_CONFLICT` si la revisión ya se resolvió (no se reabre), si
la gestación ya tiene parto confirmado o si la captura ya no puede guardarse
como se recibió, porque al admitir se repiten hoy las comprobaciones de la
captura (catálogo, responsable vigente, evidencia y estancia de la madre);
`409 ANIMAL_FOLIO_CONFLICT` si un folio de la captura ya está ocupado;
`409 IDEMPOTENCY_CONFLICT` si se reutiliza el `operation_id` con otro contenido.
Repetir la misma resolución devuelve el mismo resultado y no la aplica otra vez.

**Migración.** `core.0013_revision_duplicados_parto` agrega a `BirthReview` el
primer envío, la base de la coincidencia, la marca institucional, la resolución
y el parto admitido, con restricciones que impiden estados incoherentes (una
decisión sin responsable, motivo y versión; una captura confirmada sin parto; un
duplicado enlazado con parto propio). Su paso de datos anota las revisiones que
ya existían: la marca institucional y, si lo hay, el primer parto recibido. No
cambia su motivo, estado ni versión.

**Cómo se prueba.** `apps/reproduction/test_duplicados.py` usa las vistas
reales, sesiones reales y PostgreSQL:

```powershell
python manage.py test apps.reproduction.test_duplicados --noinput
```

Cubre A-11 (el segundo envío no agrega animales ni cambia `inventory/`), las
dos bases de coincidencia, la lista y su número fijo de consultas, las dos
decisiones con su acuse y su auditoría, repetición, versión cambiada, folio
ocupado, autoridad en ranchos independientes y afiliados, entrada estricta,
reversión completa si falla la auditoría, las restricciones de la base, el paso
de datos de la migración y, con una conexión real por petición, seis capturas
simultáneas del mismo parto (un parto y cinco revisiones) y resoluciones
simultáneas (se aplica una). Las cifras de cada corrida están en
[docs/VERIFICACIONES.md](docs/VERIFICACIONES.md#api-027--posibles-duplicados-de-parto).

**Límites y pendientes.**

- **Consolidación de dos fichas del mismo animal (A-14, tercer criterio del
  issue): no está en esta entrega.** DOC-002 la define como solicitud
  `ANIMAL_CONSOLIDATION` de `correction-requests`, que pertenece a API-025 y
  API-026; no existen en `testing`. Esta entrega no crea fichas repetidas (un
  duplicado enlazado nunca crea animales), pero tampoco las remedia: si alguien
  admite como distinto un parto que era el mismo, las fichas sobrantes solo
  podrán anularse o consolidarse cuando existan esas rutas.
- `LINK_DUPLICATE` enlaza los dos envíos a nivel de parto. No declara qué cría
  de la captura corresponde a cuál del primer parto.
- El técnico evaluador no puede resolver todavía: el catálogo 1.0 de API-009 no
  le da `correction.resolve` y su ámbito delegado no llega a estas rutas. Hoy
  resuelve la administración de la asociación.
- Las capturas que solo esperan la revisión institucional siguen sin ruta de
  resolución (API-024 a API-026). `find_first` queda disponible para que esa
  ruta vuelva a comprobar duplicados al admitir.
- `meta.receipt` en `births/` y `GET sync/operations/{operation_id}/` no existen
  en `testing` (API-021 y API-028). El resultado guardado de la captura sí cambia
  con la decisión y se ve en `captura.receipt` y al repetir el envío, pero su
  estado se lee de la revisión: `Operacion.status` no tiene `UNDER_REVIEW` ni
  `EVIDENCE_PENDING` (una captura recibida para revisión ya se guardaba como
  `CONFIRMED`) y solo cambia a `REJECTED`, con su error, al enlazarla. Esa
  operación conserva `resource_id` = la revisión. Al integrar API-021, su
  `receipt_for` y su `_replay` deben leer el estado de la revisión
  (`duplicates.capture_result`), y su versión del alta va dentro de
  `births.register_birth`.
- El parto admitido se guarda con una `Operacion` `BIRTH_CREATE` propia, con
  identificador generado por el servidor, a nombre de quien capturó y con el
  dispositivo de quien resolvió. La de la captura ya tiene su recepción y su
  resultado, y `create_birth_atomic` necesita una operación para el alta. La
  auditoría `BIRTH_CREATED` nombra a quien capturó (autor del hecho) y la
  `RESOLVE`, a quien decidió.
- El acuse de un duplicado enlazado se guarda como `REJECTED` con un error de
  validación (ADR-005: `REJECTED` ↔ 400). La alternativa `CONFLICT` con 409 es
  una decisión de contrato pendiente.
- No se agregaron comprobaciones al ensayo de concurrencia bajo el servidor: la
  autenticación y los datos de ensayo para la ruta real de partos llegan con
  API-021. La concurrencia se prueba con conexiones reales en la suite.
- El estado `ADMITTED_DISTINCT` describe la decisión sobre duplicidad; la
  captura puede seguir `UNDER_REVIEW` por la revisión institucional
  (`captura.status`).
- Una revisión anterior a la migración cuyo primer parto ya esté anulado queda
  sin primer envío y no aparece en la lista.
- No hay avisos ni plazos de atención para quien revisa (RF-19, 3.4).

[OviWeb](https://github.com/OviApp-UAG/OviWeb) usa un proxy local de /api a este servidor. [OviMobile](https://github.com/OviApp-UAG/OviMobile) consumirá sus contratos por HTTPS. Los clientes no se conectan directamente a PostgreSQL.

En el diseño de producción, API/Gunicorn y DB compartirán una EC2 Linux en contenedores distintos; S3 estará separado. Este Compose es **solo para desarrollo**: no configura AWS, TLS, respaldos, firma de secretos ni una liberación de producción. No publiques el servidor de desarrollo en internet.

La [concurrencia prevista en EC2 — SRS §1.3.1](../OviDocs/requerimientos/REQUERIMIENTOS.md#threads-api-ec2) utiliza Gunicorn WSGI con `gthread`, con perfil inicial propuesto de dos procesos y dos threads por proceso. **OPS-002 (Cloud)** debe incorporar y registrar la configuración en los artefactos de despliegue versionados de este repositorio; **API-004 y las tareas de dominio** comprueban permisos, transacciones, versiones e idempotencia con peticiones concurrentes. OPS-006/OPS-010 ajustan y miden capacidad. No exige crear threads manuales en las vistas.

Estado actual: el `Dockerfile` especifica dos workers sin activar explícitamente `gthread`/threads; `compose.yaml` sustituye ese comando por `runserver` para desarrollo. Esta documentación no modifica esos archivos ni acredita un despliegue multithread en EC2. El perfil debe implementarse y ensayarse en Linux según el SRS, con presupuesto/conexiones/memoria revisados.

Antes de compartir un entorno, genera una clave con python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())", guárdala en DJANGO_SECRET_KEY y configura las credenciales y los hosts de ese entorno. .env queda excluido de Git; nunca lo publiques.

Las reglas de producto están en el [SRS de OviDocs](https://github.com/OviApp-UAG/OviDocs/blob/main/requerimientos/REQUERIMIENTOS.md). Trabaja en una rama por cambio y abre un PR hacia testing conforme al flujo del equipo.


### Revisión conjunta API-021 / API-027 (2026-12-01)

Los rechazos de negocio interpretables del alta de parto conservan una operación
rechazada/en conflicto y su auditoría, después de revertir el parto completo.
El reintento mantiene su acuse y su error; corregir contenido requiere otra identidad.
La ruta de nacimiento conserva el retorno interno `(body, http_status, receipt)`
compartido por las entregas offline y las importaciones.

La revisión institucional pendiente se consulta en `R/birth-reviews/` y se resuelve
en `R/birth-reviews/{id}/resolve/` con `operation_id`, `base_version`, `decision`
(`APPROVE`/`REJECT`) y `motivo`. Una admisión de posible duplicado no sustituye esta
revisión. Si terminó la afiliación, resuelve el dueño con facultad de edición directa.
La resolución actualiza el parto y el acuse de la captura en una transacción.

La consolidación usa `R/correction-requests/` con `kind: ANIMAL_CONSOLIDATION`,
`resource_id`/`resource_version` de la ficha duplicada, `proposed_changes` tipado
(`canonical_animal_id`, `duplicate_animal_id`, `canonical_version`, `duplicate_version`),
`operation_id`, `motivo` y evidencia o `sin_evidencia_motivo`. La solicitud no fusiona.
El revisor resuelve en `R/correction-requests/{id}/resolve/` mediante `operation_id`,
`base_version`, `resource_version`, `decision` y `motivo`. También hay consulta y
cancelación de la solicitud pendiente. Se revalidan ambas versiones e identidades;
sexo/fechas/identificación oficial o filiaciones incompatibles y ciclos se rechazan.

La resolución conserva una identidad canónica y alias inmutable en PostgreSQL.
No se borran animales, eventos, pagos, descendientes ni sus referencias originales.
La ficha explica la identidad canónica y las identidades históricas; la genealogía
resuelve los alias conservando `historical_parent_id`. Las nuevas capturas no pueden
modificar el alias retirado. El historial consulta la familia de identidades solo
dentro del rancho autorizado. Migración nueva `0014_animal_consolidation`; renumerar
en la integración según el grafo final de migraciones.

Se escribieron regresiones para acuses rechazados, alias/descendencia, ciclos,
repetición de resolución y admisión/rechazo institucional. No fueron ejecutadas
por el asistente; la ejecución de la suite corresponde al usuario.
