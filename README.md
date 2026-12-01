# OviAPI

API REST compartida de OviApp para el móvil y el portal de asociación. Base inicial con **Python 3.12, Django 5.2 LTS, Django REST Framework y PostgreSQL 17**.

## Qué incluye

- Proyecto Django en config y aplicación core con GET /api/health/.
- Modelo de usuario extensible en accounts y su migración inicial; administrador de Django.
- Configuración mediante .env, zona America/Mexico_City y español de México.
- CORS limitado a los orígenes locales del portal. La autenticación JWT consulta cuenta y sesión en línea; los endpoints nuevos requieren autenticación por defecto.
- Dependencias fijadas en requirements.txt y configuración local con Docker Compose.

Es una base de desarrollo. El registro y la verificación de contactos se describen en «API-005: registro y verificación»; las sesiones del producto se implementan en «API-006: sesiones por dispositivo»; la afiliación institucional, en «API-013: afiliación, compartición y baja institucional». El RBAC, los módulos del rancho, S3 y la sincronización siguen pendientes según el SRS. La sesión del administrador no representa el flujo de acceso del móvil.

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

## API-013: afiliación, compartición y baja institucional

Implementa RF-02 y RF-03 en lo que toca a la afiliación: separar la creación del rancho de la
solicitud de afiliación, una sola afiliación activa por rancho, expediente compartido limitado,
baja confirmada o por plazo de 5 días hábiles sin eliminar el rancho, archivo congelado y la
regla de edición de nacimientos según el periodo de vínculo. Fuentes: REGLAS 2.2, 2.3, **2.4** y
7.1; DOC-002 §1.6.1, §1.6.2 y la tabla de afiliación de §1.6.4; MODELO_DE_DATOS («Afiliacion»,
«Solicitud y Resolucion», restricciones y estados); ACEPTACION A-02, A-03, A-15 y la variante
«A-03/A-23 — desafiliación y archivo».

Código, en `apps/associations/`: `models.py` (`Afiliacion`, `Solicitud`, `ArchivoAfiliacion`),
`services.py` (servicios y reglas, sin HTTP), `policy.py` (autorización sobre la política de API-009), `serializers.py`,
`views.py`, `urls.py`, `routes.py` (nombres de las rutas) y `settings_checks.py`. El convertidor de
ruta `uuid4` vive en `apps/core/converters.py`. El comando
`apps/core/management/commands/vencer_bajas_afiliacion.py` y la migración
`apps/core/migrations/0013_afiliaciones.py` quedan en `apps/core`, la única aplicación instalada con
la etiqueta `core`.

### Rutas

Todas bajo `/api/v1/`, con el envoltorio de ADR-001 y `X-Request-ID`. Los identificadores de ruta
son UUID v4 de 36 caracteres (mayúsculas o minúsculas); otro formato no coincide con la ruta y
es `404 NOT_FOUND`. Las escrituras exigen `operation_id` (UUID v4) y, si cambian un recurso
existente, `base_version` (DOC-002 §1.6.1, «Escrituras»). Toda respuesta de escritura con
resultado durable lleva `meta.receipt` (ADR-005 «Acuse y estados»: `operation_id`, `status`,
`received_at`, `resource_id`, `resource_version`), con esta correspondencia:

| Resultado | HTTP | `meta.receipt.status` |
|---|---|---|
| Alta, resolución o confirmación de baja aplicada | 201 / 200 | `CONFIRMED` |
| Baja pedida (la salida aún no surte efecto: espera confirmación o plazo) | 202 | `UNDER_REVIEW` |
| Repetición de esa baja cuando la salida ya surtió efecto (confirmada o vencida) | 200 | `CONFIRMED` |
| Conflicto de estado o de versión conocido | 409 `STATE_CONFLICT` / `VERSION_CONFLICT` | `CONFLICT` |
| Rechazo de validación de negocio (condiciones no vigentes, asociación inexistente) | 400 `VALIDATION_ERROR` | `REJECTED` |

En un rechazo o conflicto la respuesta conserva el error de ADR-002 (`success: false`, `error`) y
agrega `meta.receipt`; repetir el mismo `operation_id` con el mismo contenido devuelve el mismo
estado HTTP, el mismo error y el mismo acuse, con un `request_id` nuevo. No llevan acuse los
errores sin resultado de negocio: cuerpo o campos inválidos del serializador, 401/403/404,
`IDEMPOTENCY_CONFLICT` y `503`.

El acuse de la baja no es terminal: mientras la salida espera, repetirla devuelve el mismo 202
`UNDER_REVIEW`. Cuando la salida surte efecto (confirmación o vencimiento del plazo), el acuse de
esa entrega pasa a `CONFIRMED` en la misma transacción que termina la afiliación, con el
`resource_version` de la solicitud ya resuelta, y el cambio queda en la bitácora (evento `UPDATE`
del acuse, hecho por quien confirmó o por la regla `vencimiento_baja_afiliacion`). Desde entonces
la repetición responde 200 con ese acuse y el recurso actual (ADR-005: si el resultado cambia «se
devuelve o consulta el acuse actualizado con el estado HTTP correspondiente y se conserva el
historial»). No se crea otra solicitud de baja.

| Ruta | Quién | Entrada exacta | Resultado |
|---|---|---|---|
| `POST ranches/{ranch_id}/affiliations/` | Cualquier dueño vigente del rancho | `operation_id`, `association_id`, `shared_sections`, `terms_version`, `terms_accepted: true` | 201 Solicitud `AFFILIATION` `PENDING` |
| `GET ranches/{ranch_id}/affiliations/` | Dueño (todo el historial); administrador de una asociación con trámite o vínculo en curso con el rancho (solo los suyos) | `status?` (`affiliation_status`), `page`, `page_size`, `ordering` | 200 lista de afiliaciones |
| `POST ranches/{ranch_id}/affiliations/{affiliation_id}/withdraw/` | Cualquier dueño vigente | `operation_id`, `base_version` (de la afiliación), `motivo` | 202 `{withdrawal_request_id, request, resource}` |
| `GET associations/{association_id}/ranches/` | Administrador de la asociación | `nombre?`, `affiliation_status?`, `page`, `page_size`, `ordering` | 200 lista Rancho del expediente compartido vivo |
| `GET associations/{association_id}/affiliation-requests/` | Administrador | `status?`, `ranch_id?`, `page`, `page_size`, `ordering` | 200 lista Solicitud (altas y bajas) |
| `POST associations/{association_id}/affiliation-requests/{request_id}/resolve/` | Administrador independiente | `operation_id`, `base_version` (de la solicitud), `decision`: `APPROVE`/`REJECT`, `motivo` | 200 `{request, resource}` |
| `POST associations/{association_id}/affiliation-requests/{request_id}/confirm-withdrawal/` | Administrador independiente | `operation_id`, `base_version` (de la solicitud de baja), `motivo` | 200 `{request, resource}`: salida efectiva |
| `GET associations/{association_id}/archives/{affiliation_id}/` | Administrador de esa asociación | Sin filtros | 200 expediente congelado de una afiliación terminada |

Las listas usan la paginación estricta de ADR-003 con orden fijo por fecha de registro
descendente y UUID de desempate (`S/ranches/` ordena por la fecha de registro del rancho).
`ordering` solo admite ese orden, `-created_at`: DOC-002 no enumera otros. Un filtro o parámetro
desconocido, repetido o inválido es `400 VALIDATION_ERROR` con el nombre en `details[].field`.

**Formas de respuesta.**

- *Solicitud* (DOC-002 §1.6.2.F): `id`, `version`, `created_at`, `updated_at`, `kind`
  (`AFFILIATION` o `WITHDRAWAL`), `ranch_id`, `association_id`, `resource_id` (la afiliación),
  `resource_version`, `proposed_changes`, `motivo`, `evidence_ids: []`, `status`
  (`PENDING`/`APPROVED`/`REJECTED`/`CANCELLED`), `requested_by` y `resolved_by` (usuario mínimo:
  `id` = `public_id` y `nombre`), `requested_at`, `decision`, `resolved_at`, `resolution_reason`.
- *Afiliación*: `id`, `version`, fechas de registro, `ranch_id`, `association_id`, `status`
  (`affiliation_status`), `shared_sections`, `terms_version`, `requested_by`, `requested_at`,
  `active_from`, `withdrawal_requested_at`, `withdrawal_due_at`, `ended_at`.
- *Rancho compartido*: `id`, `version`, fechas, `nombre`, `pais`, `estado`, `municipio`,
  `localidad`, `ubicacion_descriptiva`, `timezone`, `upp` (o `null`) y `affiliation`
  (`id`, `association_id`, `status`). Nunca dirección, coordenadas, finanzas ni clínica.
- *Expediente congelado*: `id`, `version`, `created_at`, `affiliation`, `snapshot_at`
  (= `ended_at`), `shared_sections` y `content` (`schema_version`, `as_of`, `ranch_id`,
  `association_id` y, por sección, `status` `INCLUDED`/`NOT_AVAILABLE` y `records`).

**Errores.** `400 VALIDATION_ERROR` (campos no enumerados, tipos, motivo, secciones, condiciones
no aceptadas o distintas de las vigentes, asociación inexistente en `association_id`); `403
PERMISSION_DENIED` (ámbito visible sin la facultad: permiso no concedido en el vínculo o fuera del
techo de su perfil, trabajador del rancho, técnico o veterinario de la asociación,
autoaprobación); `404 NOT_FOUND` (rancho,
asociación, solicitud, afiliación o archivo fuera del ámbito o inexistente, mismo mensaje y
`details: []`); `409 STATE_CONFLICT` (afiliación activa o en salida, petición pendiente con la
misma asociación, solicitud ya resuelta, tipo de solicitud equivocado, asociación no activa al
pedir o aprobar, baja ya efectiva); `409 VERSION_CONFLICT` (`base_version` obsoleta, o la
afiliación objetivo cambió de versión desde que se pidió el trámite); `409
IDEMPOTENCY_CONFLICT` (mismo `operation_id` con otro contenido); `503 SERVICE_UNAVAILABLE` (no
hay condiciones de afiliación publicadas). Sin sesión o con la cuenta suspendida o inactiva el
contrato pide `401 AUTHENTICATION_REQUIRED`, y así se responde desde que `testing` trae el
autenticador JWT de API-006 (antes `SessionAuthentication` lo entregaba como `403
PERMISSION_DENIED`).

### Reglas aplicadas

- **Alta separada de la creación** (RF-02). Pedirla crea una `Afiliacion` `PENDING` y su
  `Solicitud`; no cambia nada del rancho, no crea vínculos y no da acceso al veterinario de la
  asociación (A-02). Pendiente o rechazada, el rancho sigue operando.
- **Secciones** (catálogo `SECTION`). DOC-002 nombra el catálogo pero no publica sus códigos; se
  usan `IDENTIFICATION`, `INVENTORY`, `BIRTHS`, `FILIATION`, `PROCEDURES` (expediente
  institucional que concede toda afiliación, REGLAS 2.4) y `HEALTH`, `FINANCE` (opcionales, solo
  por concesión expresa). Se guarda la unión de las institucionales con lo pedido; `[]` no retira
  el expediente obligatorio. Códigos desconocidos, en minúsculas o repetidos: 400 con la ruta
  `shared_sections[i]`.
- **Condiciones.** `terms_version` (1 a 32 caracteres, el `VersionCatalogo` de DOC-002 §1.6.2.B;
  el mismo límite del modelo y de `AFFILIATION_TERMS_VERSION`) debe ser la vigente y
  `terms_accepted` el booleano `true`. Una
  versión distinta de la vigente es un rechazo de negocio con acuse `REJECTED`, como una asociación
  inexistente.
- **Una afiliación activa.** Con una afiliación `ACTIVE` o `WITHDRAWAL_PENDING` vigente no se
  admite otra alta (409), y solo una petición pendiente por rancho y asociación. Aprobar una alta
  cancela por el sistema (`afiliacion_aprobada_en_otra_asociacion`) las demás pendientes del mismo
  rancho: su afiliación queda `REJECTED` y su solicitud `CANCELLED` con la explicación neutral
  «Cancelada por el sistema.», que no revela a la otra asociación que el rancho se afilió a otra; la
  causa exacta queda solo en `system_rule` de la bitácora, que no se expone por ninguna ruta.
- **Resolución.** Solo el administrador de la asociación de la solicitud, con `Motivo` de 10 a
  1,000 caracteres tras recortar (se cuentan caracteres, no bytes). Quien pidió el trámite no lo
  resuelve aunque además sea administrador, ni un dueño vigente del rancho (REGLAS 2.3 «sin
  autoaprobación»; si no hay revisor independiente queda pendiente). Aprobar fija `active_from`;
  rechazar deja la afiliación `REJECTED`. Una asociación no `ACTIVE` puede rechazar pero no aprobar.
  Resolver un alta o confirmar una baja exige además que la afiliación objetivo siga en la versión
  registrada en la solicitud (`resource_version`); si cambió, `409 VERSION_CONFLICT` sin aplicar
  nada (MODELO_DE_DATOS, «Solicitud con versión objetivo ya cambiada»).
- **Baja.** Cualquier dueño vigente, con `Motivo`: la afiliación pasa a `WITHDRAWAL_PENDING` con
  `withdrawal_requested_at` y `withdrawal_due_at`, se crea la `Solicitud` `WITHDRAWAL` (su `id` es
  `withdrawal_request_id`, distinto de `meta.request_id`) y desde ese instante se retiran `HEALTH` y
  `FINANCE` de `shared_sections`. Mientras corre el plazo, el expediente institucional se sigue
  compartiendo.
- **Salida efectiva** (`ENDED`, `ended_at`): al confirmarla el administrador o al vencer el
  plazo. En la misma transacción se resuelve la solicitud de baja, se cierran por el sistema
  (`cierre_tramites_por_salida`) los trámites pendientes entre el rancho y esa asociación y se
  congela el expediente. Nunca se elimina el rancho, sus animales ni la afiliación; una
  reafiliación posterior es otra fila con su propia fecha efectiva.
- **Plazo de 5 días hábiles** (`apps.associations.services.fecha_limite_baja`). Días hábiles: lunes a
  viernes en America/Mexico_City, sin las fechas de `AFFILIATION_NON_WORKING_DAYS`. Empieza a
  contar el día hábil siguiente al de la solicitud y vence al terminar el quinto, es decir, a las
  00:00 del día natural siguiente en esa zona. Ejemplos: pedida el viernes 27 de noviembre de 2026
  a las 23:30 (o el sábado 28), vence el sábado 5 de diciembre a las 00:00. La fecha límite se
  calcula y guarda al pedir la baja; cambiar después la lista de días inhábiles no la mueve.
- **Vencimiento.** Una baja con el plazo cumplido ya se trata como terminada aunque nadie la haya
  materializado: las lecturas calculan el estado efectivo sin escribir (`status: ENDED`,
  `ended_at` = fecha límite; la solicitud de baja aparece `APPROVED`, `decision: APPROVE` y
  `resolved_by: null`, igual que al materializarse) y
  `S/ranches/` deja de mostrar el rancho. Toda acción POST sobre ella (pedir alta, resolver,
  pedir o confirmar baja) primero la termina de forma atómica e idempotente con `ended_at` = fecha
  límite exacta y actor de sistema `vencimiento_baja_afiliacion`; confirmarla entonces responde
  `409 STATE_CONFLICT`. El comando `vencer_bajas_afiliacion` hace lo mismo para todas.
- **Ningún GET escribe** (ADR-008: «GET consulta y no cambia negocio»). `S/archives/` de una baja
  vencida que la tarea del servidor aún no registró responde 200 con el expediente al corte, pero
  no termina la afiliación ni guarda el archivo ni la bitácora: lo arma con el mismo procedimiento
  del término dentro de una transacción que siempre se revierte
  (`services.consultar_expediente`), así que el contenido, el corte y la identidad son los que
  tendrá el registro definitivo. La identidad del expediente se deriva de la de su afiliación
  (`services.identidad_del_archivo`); solo `created_at` cambia, porque es la hora en que el
  servidor lo registra.
- **Filtro `nombre`** de `S/ranches/`: se recorta y debe tener de 2 a 120 caracteres (DOC-002
  §1.6.2.B); fuera de ese rango, 400.
- **Expediente compartido vivo** (`S/ranches/`): solo afiliaciones `ACTIVE` o `WITHDRAWAL_PENDING`
  no vencidas de esa asociación. Consultar una asociación no abre otra ni otro rancho (A-03).
- **Expediente congelado** (`ArchivoAfiliacion`): se escribe una sola vez al pasar a `ENDED`, con
  lo compartido en ese instante (`snapshot_at` = `ended_at`): identificación del rancho, inventario
  (estancias vigentes en esa fecha con su folio vigente en ese instante, sexo, raza, color,
  ingreso, nacimiento y calidad del registro), partos registrados hasta entonces (fecha, madre,
  estado y conteos de vivos y mortinatos) y los trámites de la afiliación. `FILIATION`, `HEALTH` y
  `FINANCE` aparecen como `NOT_AVAILABLE`: aún no hay modelos de parentesco, sanidad ni finanzas.
  No incluye cambios posteriores a la salida (RF-03; REGLAS 7.1), aunque el término por plazo se
  materialice tarde:
  - Lo **creado** después del corte (`created_at > snapshot_at`) no entra.
  - Lo creado antes y **modificado** después (`updated_at > snapshot_at`: animal, estancia,
    folio, parto, cría y el propio rancho, incluidos nombre y ubicación) se muestra con sus valores
    del corte reconstruidos de la bitácora inmutable: si los eventos de ese recurso posteriores al
    corte forman una cadena de versiones completa hasta la versión actual, cada campo tocado toma
    el `before` del primer evento posterior que lo cambió. Si no hay eventos, la cadena tiene un
    hueco o el valor está redactado, los campos de ese registro quedan en `null` y el registro
    lleva `no_disponible: {campos, motivo: "MODIFIED_AFTER_EXIT", explicacion: "No disponible:
    modificado después de la salida."}`; nunca se muestra el valor nuevo. Una estancia cuya vigencia
    no puede reconstruirse aparece marcada en lugar de omitirse.
  - La vigencia de estancias y folios se decide con esos valores del corte. `PROCEDURES` son los
    trámites de esta afiliación con el estado que el propio término fija.
  - Toda escritura futura sobre datos del rancho (API-011, API-025, API-026…) debe llamar a
    `apps.associations.services.materializar_vencimientos_del_rancho(rancho_id)` antes de abrir su
    transacción y registrar su evento con `before`/versiones
    (`apps.auditing.services.registrar_auditoria`):
    así el término se congela antes del cambio y, si no, la bitácora permite reconstruirlo.

  El modelo y disparadores de la base impiden modificarlo o borrarlo. Tras la salida, la asociación ya no ve el rancho en
  `S/ranches/` ni puede usar `ranches/{id}/affiliations/` (404); solo el archivo.
- **Nacimientos según el periodo de vínculo** (A-15; REGLAS 2.4 y 3.4):
  `apps.associations.services.regla_edicion_nacimiento(rancho_id=…, registrado_en=…, en=None)` y
  `regla_edicion_parto(parto)` devuelven si editar ese nacimiento exige corrección institucional.
  Se usa la **fecha de registro central** del parto (`Parto.created_at`), no la fecha efectiva: las
  reglas hablan de nacimientos «registrados durante una afiliación activa» y ese instante no lo
  elige quien captura. Requiere corrección si hay un vínculo vigente (activo o con salida pendiente
  no vencida) y el parto se registró desde que ese vínculo empezó; si se registró antes, después de
  salir o durante un vínculo ya terminado (aunque exista una reafiliación posterior), edición
  directa con historial.
- **Idempotencia** (ADR-005). Cada escritura usa el registro central `Operacion` por cuenta y
  `operation_id`, con huella del contenido normalizado. Repetir con el mismo contenido devuelve el
  mismo estado HTTP y el mismo recurso sin aplicar otra vez el cambio, también si el primer
  resultado fue un rechazo o conflicto conocido (se guarda en la misma transacción que la
  operación); otro contenido es `409 IDEMPOTENCY_CONFLICT`. La autorización se revisa en cada envío.
  Son escrituras en línea: `Operacion.device_id` queda nulo y `response_data` guarda el resultado
  (ver «Límites»).
- **Concurrencia.** Toda transición bloquea en orden fijo el rancho (`FOR NO KEY UPDATE`, que no
  frena las altas de registros que lo referencian), sus afiliaciones y sus solicitudes pendientes
  por identidad. Dos aprobaciones simultáneas del mismo rancho dan exactamente un 200 y un 409, y
  dos dueños que piden la baja a la vez, un 202 y un 409 con una sola solicitud de baja. Las
  restricciones `uniq_active_afiliacion_ranch`, `uniq_pending_afiliacion_ranch_association`,
  `uniq_pending_alta_ranch_association`, `uniq_solicitud_tipo_por_afiliacion` y la de archivo único
  son el último resguardo: su `IntegrityError` (dentro del punto de guardado de la acción) se
  traduce a `409 STATE_CONFLICT` con acuse `CONFLICT`; otra restricción no se oculta. Si el plazo
  vence entre la comprobación previa y el bloqueo, la acción termina la afiliación por plazo en la
  misma transacción (`ended_at` = fecha límite, actor de sistema) y responde `409 STATE_CONFLICT`.
- **Bitácora** (API-055): cada transición escribe en su misma transacción un evento con actor (o
  regla de sistema), motivo y versiones antes/después: `CREATE` (afiliación y solicitud al pedir
  el alta, solicitud de baja, expediente congelado), `RESOLVE` (aprobación o rechazo; resolución de
  la baja), `WITHDRAW` (petición de baja), `CLOSE` (salida efectiva) y `CANCEL` (cierres por el
  sistema). Las acciones ya estaban en `apps.auditing.services.ACCIONES`; se agregaron las reglas de sistema
  `vencimiento_baja_afiliacion`, `afiliacion_aprobada_en_otra_asociacion` y
  `cierre_tramites_por_salida`. Las acciones del dueño van al ámbito del rancho; las de la
  asociación y del sistema, al de la asociación. Las cuentas se registran por `public_id`.

### Autorización

`apps/associations/policy.py` tiene una función de decisión por acción y todas pasan por la
política de API-009 (`apps.accounts.access_policy.evaluate_access`): cuenta activa, vínculo
`ACTIVE` dentro de `valid_from`/`valid_until`, perfil existente en el catálogo versionado y permiso
presente a la vez en el techo del perfil y en `Vinculo.permissions`. La concesión es obligatoria:
un vínculo `OWNER` o `ASSOCIATION_ADMIN` sin el permiso concedido recibe 403. Deniega por omisión
y nunca usa `is_staff`/`is_superuser`.

| Ruta | Ámbito evaluado | Permiso | Regla propia de afiliación |
|---|---|---|---|
| `POST ranches/{id}/affiliations/` | Rancho | `affiliation.request` | Vínculo directo de perfil `OWNER` en el rancho |
| `POST ranches/{id}/affiliations/{id}/withdraw/` | Rancho | `affiliation.request_withdrawal` | Vínculo directo de perfil `OWNER` en el rancho |
| `GET ranches/{id}/affiliations/` (dueño) | Rancho | `ranch.read` | Vínculo directo de perfil `OWNER`; ve todo el historial |
| `GET ranches/{id}/affiliations/` (asociación) | Asociación | `affiliation.resolve` | Solo con trámite o vínculo en curso con el rancho, y solo sus afiliaciones |
| `GET associations/{id}/affiliation-requests/` | Asociación | `affiliation.resolve` | — |
| `POST …/resolve/` y `…/confirm-withdrawal/` | Asociación | `affiliation.resolve` | No resuelve quien pidió el trámite ni un dueño vigente del rancho |
| `GET associations/{id}/ranches/` | Asociación | `affiliation.read_shared` | — |
| `GET associations/{id}/archives/{id}/` | Asociación | `affiliation.read_frozen_archive` | Solo afiliaciones terminadas de esa asociación |

- **Dueño.** `Ranch.official_owner` sin vínculo vigente no basta. Un administrador institucional
  no pide el alta ni la baja por el rancho aunque su perfil tenga `affiliation.request` en el
  catálogo: sin vínculo directo en el rancho estas rutas responden 404.
- **«Cualquier dueño» (REGLAS 2.4).** No hace falta el dueño oficial ni el acuerdo de todos: basta
  un dueño. Pero API-009 hace obligatoria la concesión, así que un codueño al que no se concedió
  `affiliation.request_withdrawal` recibe 403 al pedir la baja. API-011 concede al dueño oficial
  todo el techo de `OWNER`, de modo que siempre queda al menos un dueño que puede pedirla.
- **Técnico evaluador y veterinario institucional** (`EVALUATOR_TECH`, `ASSOCIATION_VET`): su perfil
  exige acreditación profesional y esta política no entrega a `evaluate_access` un lector de
  acreditaciones (el de API-009, `apps/accounts/credentials.py`, las verifica por rancho y estas
  rutas son de la asociación), así que reciben 403 aunque tengan `affiliation.read_shared`
  concedido. El contrato habla de «técnico asignado»; las asignaciones
  son de API-014.
- **Perfil fuera del catálogo**: 403. El catálogo de API-009 usa `EVALUATOR_TECH`, `PRIVATE_VET` y
  `ASSOCIATION_VET`; los códigos de DOC-002 §1.6.2 (`EVALUATOR`, `PRIVATE_VETERINARIAN`,
  `ASSOCIATION_VETERINARIAN`) no existen en él (ver «Límites»).
- Quien es trabajador (u otro perfil no dueño) del rancho y a la vez revisor de una asociación con
  trámite o vínculo en curso con él ve en `GET ranches/{id}/affiliations/` solo las afiliaciones
  con esa asociación (el alcance de su vínculo institucional, no el del dueño).
- **Cuenta suspendida o inactiva**: se rechaza antes de mirar ningún recurso, con la misma
  respuesta exista o no. Es el `401 AUTHENTICATION_REQUIRED` del contrato.
- **La autorización se repite al guardar** (ADR-004). Cada escritura vuelve a evaluar la misma
  decisión dentro de su transacción, con el rancho y sus trámites ya bloqueados. Si el vínculo o
  el permiso se retiró entre la comprobación de la vista y el guardado, responde 403 o 404 y no
  deja operación, acuse ni cambio.
- Recurso de otro ámbito → 404 genérico; ámbito visible sin la facultad → 403.

### Configuración nueva

| Variable | Por omisión | Uso |
|---|---|---|
| `AFFILIATION_TERMS_VERSION` | vacía | Versión vigente de las condiciones de afiliación. Vacía: `POST ranches/{id}/affiliations/` responde 503. Con `DJANGO_DEBUG=false` el servidor no arranca si empieza con `dev-` (`.env.example` trae `dev-provisional-0`) |
| `AFFILIATION_NON_WORKING_DAYS` | vacía | Fechas `AAAA-MM-DD` separadas por comas que no cuentan como días hábiles, además de sábado y domingo. Una fecha mal escrita impide arrancar |

Ninguna es secreta. Un `.env` existente sin `AFFILIATION_TERMS_VERSION` deja las altas en 503
hasta agregarla.

### Comando de vencimiento

```powershell
.venv\Scripts\python.exe manage.py vencer_bajas_afiliacion
```

Termina cada baja cuyo plazo venció y escribe cuántas revisó y cuántas terminó esa ejecución. Es
idempotente y seguro con concurrencia: cada afiliación se termina en su propia transacción con los
mismos bloqueos que una confirmación, así que dos ejecuciones simultáneas, o una ejecución y una
confirmación por la API, dan una sola transición, un solo evento y un solo expediente. Se programa
fuera del servidor web (cron, Programador de tareas de Windows o un contenedor de una sola
ejecución), por ejemplo cada día a las 00:05 de America/Mexico_City, porque los plazos vencen a
medianoche. No usa hilos ni tareas dentro de Gunicorn. Mientras no corra, las lecturas y acciones
ya tratan la baja como terminada.

### Cómo se prueba

- `apps/associations/test_afiliaciones.py`: plazo de días hábiles (fines de semana, días inhábiles, viernes por
  la noche, sábado, zona horaria), alta, resolución, expediente vivo, baja, vencimiento, archivo,
  bitácora y A-15, por las rutas reales con `force_authenticate`. Incluye A-02 (el rancho registra
  partos con la solicitud pendiente y rechazada; la afiliación no crea vínculos ni da acceso al
  veterinario), A-03 (otro rancho u otra asociación → 404 sin datos; trabajador → 403;
  administrador ajeno no resuelve), autoaprobación, motivo corto/largo/solo espacios, condiciones
  no aceptadas, secciones desconocidas, UUID mal formado, idempotencia y la instantánea que no
  cambia con animales, partos y cambios del rancho posteriores a la salida. También: acuses de
  ADR-005 (409 `CONFLICT` y 400 `REJECTED` en el primer envío y en la repetición, 202
  `UNDER_REVIEW`, el acuse de la baja que pasa a `CONFIRMED` y responde 200 al confirmarse o
  vencer, sin acuse en `IDEMPOTENCY_CONFLICT`), el expediente de una baja vencida consultado sin
  escribir y con la misma identidad que el registro definitivo, la autorización repetida dentro
  de la transacción (permiso retirado entre la vista y el guardado, en las cuatro escrituras), el
  filtro `nombre` de 2–120 recortado, `terms_version` de 32 caracteres, la traducción de la restricción
  `uniq_pending_afiliacion_ranch_association` a 409 saltándose los bloqueos, versión objetivo
  cambiada, la instantánea materializada tarde (valor anterior desde la bitácora, campos «no
  disponible» sin bitácora, rancho renombrado o reubicado, materialización a tiempo), la
  restricción `operation_device_or_online_result` (sin dispositivo ni resultado en línea falla en
  la base), el resultado en línea que guarda cada operación aplicada o rechazada y la reversión de
  `0013` con operaciones de afiliación ya guardadas.
- `apps/associations/test_afiliaciones_concurrencia.py` (`TransactionTestCase`, hilos reales sobre PostgreSQL):
  dos aprobaciones simultáneas de afiliaciones del mismo rancho en dos asociaciones (tres rondas),
  la misma aprobación y la misma alta enviadas dos veces a la vez, confirmaciones de baja simultáneas con dos
  ejecuciones del vencimiento, dos dueños pidiendo la baja a la vez y el plazo que vence entre la
  comprobación previa y el bloqueo (determinista: el bloqueo espera a que el reloj real pase la
  fecha límite). «Aprobar un alta mientras otro dueño pide la baja de una afiliación del mismo
  rancho» no es alcanzable: con una afiliación activa no puede haber altas pendientes (aprobar
  cancela las demás y pedir otra responde 409).
- Ensayo de concurrencia (`tools/ensayo_concurrencia.py`, ver `docs/VERIFICACIONES.md`): las mismas
  dos carreras contra el servidor real (`gthread` o `hilos`), por las rutas del producto y con el
  comando en procesos propios.

### Límites de esta entrega

- **Sin conectar todavía con API-011** (ranchos y codueños, ya en `testing`). Las pruebas y el
  ensayo de afiliación siguen creando ranchos, asociaciones y vínculos por ORM, y el ensayo prepara
  también por ORM las bajas con plazo vencido. Las escrituras de rancho de API-011 aún no llaman a
  `materializar_vencimientos_del_rancho` ni registran `before`/versiones al editar el rancho (ver
  «Instantánea materializada tarde»).
- **Baja efectiva en módulos compartidos.** La política común, listados de ranchos,
  altas y partos respetan `withdrawal_due_at` aunque el comando aún no haya materializado
  el archivo. El comando sigue siendo necesario para registrar la salida y su expediente.
- **Códigos de perfil**: la autorización usa el catálogo de API-009, cuyos códigos
  (`EVALUATOR_TECH`, `PRIVATE_VET`, `ASSOCIATION_VET`) difieren de los de DOC-002 §1.6.2
  (`EVALUATOR`, `PRIVATE_VETERINARIAN`, `ASSOCIATION_VETERINARIAN`). Hay que alinear el contrato o
  el catálogo; mientras tanto un vínculo con un código de DOC-002 recibe 403.
- **Expediente congelado por asociación**: `S/archives/` evalúa `affiliation.read_frozen_archive`
  en el ámbito de la asociación y la vista limita el archivo a esa asociación. No usa la variante
  por rancho, fecha del hecho y sección de API-009, pensada para consultar hechos sueltos.
- **Ámbito profesional.** Las rutas institucionales exigen acreditación verificable en
  los ranchos asignados; técnicos sin asignación no ven expedientes ni resuelven solicitudes.
  La persistencia de asignaciones y el catálogo 1.1 dependen de API-014.
- **Con API-006** (ya en `testing`) sin credenciales se responde el 401 del contrato. Las pruebas
  de afiliación siguen autenticando con `force_authenticate`, no con la sesión JWT real.
- **`Operacion.device_id` nulo: desviación de MODELO_DE_DATOS** (tabla de `Operacion`, donde
  `device_id` es requerido). Las escrituras en línea de afiliación no reciben dispositivo (no usan
  el `device_id` de la sesión de API-006 ni la sincronización de API-028), así que lo guardan
  nulo, igual que las de API-011. Se usa el mismo mecanismo que
  esa entrega dejó en `core.0004_ranch_owner_lifecycle`: la restricción
  `operation_device_or_online_result` exige `device_id` o un resultado en línea en `response_data`.
  Las operaciones de afiliación guardan ahí qué produjeron (`request_id` y `affiliation_id`) o el
  error conocido con el que terminaron (`error`, igual a `safe_error`); no guardan el cuerpo de la
  respuesta, porque una repetición responde con el recurso actual y el acuse de esa entrega. Hay
  que pedir el ajuste documental del modelo (dispositivo anulable para escrituras en línea, o un
  dispositivo «en línea» de API-006).
- **Reversión de `0013` con datos**: las operaciones de afiliación no se borran ni se alteran (la
  bitácora las referencia con llave protegida y es inmutable, y borrarlas permitiría aplicar otra
  vez esas operaciones); conservan `device_id` nulo y su resultado en línea, que `0004` admite.
  Revertir elimina las tablas `Solicitud` y `ArchivoAfiliacion` y sus datos, como cualquier
  reversión de esquema.
- **Técnicos** sin acreditación verificable ni asignaciones (API-014): no resuelven ni consultan.
- **Calendario de días inhábiles por definir**: la lista configurable está vacía por omisión.
- **Plazo de conservación del archivo** pendiente de DOC-007 (REGLAS 7.1): no se borra nada ni hay
  vencimiento del archivo.
- **Regla de nacimientos unificada.** La filiación consulta `requiere_correccion_animal`:
  registro central del parto/animal frente a la vigencia efectiva de la afiliación.
- **Trámites productivos al salir.** Filiaciones pendientes se remiten (`REFERRED`) y
  partos institucionales conservan captura y estado En revisión con motivo
  `AFFILIATION_ENDED_OWNER_REVIEW`; la decisión del dueño pertenece a la ruta de API-027.
- **Identidad del expediente derivada**: el `id` del expediente congelado tiene forma de UUID v4
  pero se deriva de la afiliación con SHA-256 (`services.identidad_del_archivo`), no se genera al
  azar como pide ADR-008 para los identificadores nuevos. Es lo que permite que `S/archives/`
  muestre, antes de registrar el término, la misma identidad que tendrá el registro definitivo.
- **Notificación** al responsable institucional (REGLAS 2.4) no implementada: no hay canal de
  avisos. La baja aparece en `S/affiliation-requests/` como `PENDING`.
- **Condiciones de afiliación**: no existe su texto ni su catálogo; hay una sola versión vigente
  global (`AFFILIATION_TERMS_VERSION`), no una por asociación.
- **Resolución embebida**: la decisión, el revisor, el instante y el motivo se guardan en la propia
  `Solicitud` (subconjunto compatible de «Solicitud y Resolucion»); `resolution_id` de la bitácora
  apunta a la solicitud. Una tabla de resoluciones propia, si hace falta, llegará con API-025/026.
- **Instantánea materializada tarde**: los valores al corte se reconstruyen solo con la bitácora
  (ver «Expediente congelado»). Los módulos de `testing` ya modifican esos datos sin materializar
  antes: API-011 edita el rancho sin `before`/versiones en la bitácora, y API-012 cierra estancias
  en las salidas (`apps/health/services.py`), cambia corrales en los destetes
  (`apps/animals/weaning.py`) y actualiza animales (`apps/animals/views.py`,
  `apps/animals/parentage.py`). Si algo de eso ocurre después de un plazo vencido y antes de que
  el término se materialice, los campos sin cadena de bitácora quedan «no disponible» en el
  expediente, nunca con el valor nuevo: no se filtra información posterior al corte, pero el
  expediente de una baja registrada tarde puede salir incompleto. Los servicios que modifiquen
  datos del rancho deben materializar antes y auditar sus cambios.
- Una baja que surte efecto por plazo queda como solicitud `APPROVED` con `decision: APPROVE` y sin
  revisor (`resolved_by_rule = vencimiento_baja_afiliacion`): DOC-002 no tiene un estado propio
  para «surtió efecto por plazo».
- `GET R/` (detalle del rancho) y `GET ranches/` de la cuenta son de API-011, no de esta entrega.

## Estructura

```text
config/                     Configuración, rutas, WSGI y ASGI
apps/
  accounts/                 Usuarios, registro y verificación de contactos
  associations/             Asociaciones y afiliación institucional (API-013)
  ranches/                  Ranchos, vínculos e invitaciones de codueños
  animals/                  Inventario, folios, mediciones y estancias
  reproduction/             Gestación, parto y crías
  health/, nutrition/       Paquetes reservados para sanidad y nutrición
  finances/, reports/       Paquetes reservados para finanzas y reportes
  synchronization/          Operaciones e idempotencia
  auditing/                 Eventos y escritura de auditoría
  storage/                  Paquete reservado para almacenamiento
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

### API-014 · Listado institucional de miembros (issue #21)

`GET /api/v1/associations/{association_id}/members/` lista vínculos de la
asociación solicitada. Admite `profile`, `status` y la paginación común
(`page`, `page_size`, `ordering`). Reutiliza los modelos `Association` y
`Vinculo`, la sesión JWT de API-006 y los permisos versionados de API-009.
Requiere un vínculo vigente de administrador con permiso de lectura de
miembros. Los perfiles se publican con los códigos del catálogo existente y
la respuesta incluye el UUID público de la cuenta, sin contactos ni
credenciales. El ámbito se aplica antes de contar y paginar.

Las pruebas de integración en `apps/associations/test_members.py` usan sesiones
centrales persistentes y JWT. Cubren autorización, cuentas y vínculos inactivos,
aislamiento entre asociaciones, filtros, paginación, listado vacío y
minimización de datos. También ejercitan la aceptación de API-012 para verificar
que la incorporación institucional del veterinario no sustituye la invitación
del dueño ni la acreditación vigente.

**Correcciones de la revisión técnica**

- **P2, consistencia de autorización.** El listado bloquea solo el vínculo activo
  del actor en la asociación, la misma fila que bloquean las mutaciones de API-009.
  Tras adquirir el bloqueo, evalúa perfil, estado, vigencia y permiso con una
  referencia temporal común. Materializa la página antes de liberar la fila.
  Si la revocación confirma primero, el listado se deniega. Si el listado bloquea
  primero, la revocación puede confirmar después de materializar la página.
  La prueba determinista usa dos conexiones, la revocación real de API-009 y
  `pg_blocking_pids()` para comprobar la espera antes de verificar el `404`.
  El bloqueo del vínculo no serializa cambios independientes de cuenta,
  sesión o asociación.
- **P2, vigencia.** Los vínculos revocados, vencidos o futuros devuelven
  `permissions: []` y conservan estado, fechas y concesiones persistidas.
- **P2, JSON inválido.** El listado y el evaluador de API-009 comparten la
  normalización defensiva. Las estructuras inválidas no conceden permisos y
  la proyección no reescribe las concesiones guardadas.
- **P3, cobertura de filtros.** Las pruebas verifican perfil y estado por
  separado y combinados, con páginas, conteos y aislamiento entre asociaciones.
- **P3, privacidad del error.** Las pruebas comparan los cuerpos de los `404`
  salvo `request_id`, incluso con un filtro inválido sobre un ámbito ajeno.

**Validación reportada en PostgreSQL sobre una rama aislada de Neon**

| Etapa | Pruebas aprobadas | Duración |
|---|---:|---:|
| Histórica, API-014 antes de las correcciones | 13 | 20.423 s |
| Histórica, regresiones de ranchos y API-009 | 39 | 151.745 s |
| Posterior, `apps.associations.test_members` | 16 | 43.067 s |
| Posterior, `apps.ranches.test_api` y `apps.accounts.test_access_policy` | 39 | 152.445 s |
| Posterior, suite completa de Django | 583 | 1919.881 s |

La validación histórica suma 52 pruebas. La posterior suma 55 pruebas
específicas y de regresión. La suite completa se ejecutó con
`python manage.py test --verbosity 2 --noinput` y terminó en `OK`, con
0 fallidas y 0 omitidas. Django eliminó la base temporal `test_neondb`.
Las 583 pruebas son evidencia histórica de la base `1546ba4`.

**Validación posterior a la integración de testing**

El commit `c4bb2e8db89f5ec92518fa352a66881ce90b8f82` integra la base
`b365419`, incluido el PR #74 de API-010. En PostgreSQL aislado de Neon se
ejecutaron y aprobaron 254 pruebas en 1462.257 s, con 0 fallos, 0 errores y
0 omisiones. La limpieza de `test_neondb` terminó sin errores reportados.
El comando de esa ejecución no está confirmado, por lo que el resultado se
registra sin atribuirlo a módulos específicos.

La suite completa de Django sobre `b365419` aprobó 615 pruebas en
1996.533 s, con 0 fallos, 0 errores y 0 omisiones. La limpieza de
`test_neondb` terminó sin errores reportados. La configuración de la
ejecución fue `CONTACT_VERIFICATION_REQUIRED=true`,
`OVIAPI_RUN_POSTGRES_VERSION_TESTS=1` y `PYTHON_DOTENV_DISABLED=1`.

Una interrupción de conectividad con Neon invalidó como evidencia concluyente
la corrida anterior de 221 pruebas con 56 errores. Se recuperó la conexión y
se identificó la base temporal residual antes de repetir la validación.
Los resultados de las distintas ejecuciones se registran por separado.

**P2 residual de API-009.** El escritor de concesiones de permisos aún calcula
los permisos del delegador por separado. Queda pendiente que reutilice la
normalización defensiva y que se verifique su comportamiento con JSON inválido.

La revisión de API-014 completa las invitaciones internas institucionales, asignaciones
persistidas de técnicos/veterinarios y revocación HTTP. Las escrituras devuelven acuses
idempotentes con ámbito de asociación, sin usar un rancho ficticio. La migración
`core.0013_institutional_members` agrega `InstitutionalInvitation`, las asignaciones
`Vinculo.delegated_ranches` y el ámbito de asociación de `Operacion`; al integrar ramas
con migraciones 0013 hermanas deben conservarse sus dependencias y orden completo.

| Ruta | Resultado |
|---|---|
| POST `associations/{id}/member-invitations/` | Invitación interna por teléfono; vigencia 7 días |
| GET `invitations/` | Incluye invitaciones institucionales propias verificadas |
| POST `invitations/{id}/accept/` o `reject/` | Aceptación explícita con versión y operación estable |
| PATCH `associations/{id}/members/{member}/assignments/` | Ranchos del ámbito institucional, motivo y versión |
| POST `associations/{id}/members/{member}/revoke/` | Retira solo vínculo institucional, conserva cuenta e historia |

La emisión y aceptación intersectan permisos del perfil con la concesión vigente del
administrador; retirar una facultad invalida la invitación que todavía la solicita.
La aceptación vuelve a validar emisor, teléfono, asociación, perfil y ranchos. Incorporar
un veterinario nunca crea su vínculo de rancho: sigue necesitando invitación del dueño,
acreditación y asignación institucional. Los cambios de asignación incrementan
`access_revision`; la política común consulta las asignaciones persistidas.

El catálogo 1.1 agrega facultades de resolución al técnico solo con concesión explícita.
Una restricción elimina validación clínica del técnico también en 1.0. Los vínculos
anteriores no ganan facultades de resolución automáticamente. El escritor de permisos
usa la misma normalización defensiva de JSON que el evaluador.

Se escribieron regresiones de invitación/aceptación, retiro de facultades del emisor,
ámbito, ausencia de acceso automático al rancho y reintento de revocación. No se ejecutó
ninguna prueba durante esta revisión; la suite la ejecutará el usuario.

[OviWeb](https://github.com/OviApp-UAG/OviWeb) usa un proxy local de /api a este servidor. [OviMobile](https://github.com/OviApp-UAG/OviMobile) consumirá sus contratos por HTTPS. Los clientes no se conectan directamente a PostgreSQL.

En el diseño de producción, API/Gunicorn y DB compartirán una EC2 Linux en contenedores distintos; S3 estará separado. Este Compose es **solo para desarrollo**: no configura AWS, TLS, respaldos, firma de secretos ni una liberación de producción. No publiques el servidor de desarrollo en internet.

La [concurrencia prevista en EC2 — SRS §1.3.1](../OviDocs/requerimientos/REQUERIMIENTOS.md#threads-api-ec2) utiliza Gunicorn WSGI con `gthread`, con perfil inicial propuesto de dos procesos y dos threads por proceso. **OPS-002 (Cloud)** debe incorporar y registrar la configuración en los artefactos de despliegue versionados de este repositorio; **API-004 y las tareas de dominio** comprueban permisos, transacciones, versiones e idempotencia con peticiones concurrentes. OPS-006/OPS-010 ajustan y miden capacidad. No exige crear threads manuales en las vistas.

Estado actual: el `Dockerfile` especifica dos workers sin activar explícitamente `gthread`/threads; `compose.yaml` sustituye ese comando por `runserver` para desarrollo. Esta documentación no modifica esos archivos ni acredita un despliegue multithread en EC2. El perfil debe implementarse y ensayarse en Linux según el SRS, con presupuesto/conexiones/memoria revisados.

Antes de compartir un entorno, genera una clave con python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())", guárdala en DJANGO_SECRET_KEY y configura las credenciales y los hosts de ese entorno. .env queda excluido de Git; nunca lo publiques.

Las reglas de producto están en el [SRS de OviDocs](https://github.com/OviApp-UAG/OviDocs/blob/main/requerimientos/REQUERIMIENTOS.md). Trabaja en una rama por cambio y abre un PR hacia testing conforme al flujo del equipo.

Correcciones de revisión API-013: se escribieron regresiones de corte efectivo,
registro central y remisión sin pérdida de capturas. No se ejecutaron pruebas en esta revisión.
