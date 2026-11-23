# OviAPI

API REST compartida de OviApp para el móvil y el portal de asociación. Base inicial con **Python 3.12, Django 5.2 LTS, Django REST Framework y PostgreSQL 17**.

## Qué incluye

- Proyecto Django en config y aplicación core con GET /api/health/.
- Modelo de usuario extensible en accounts y su migración inicial; administrador de Django.
- Configuración mediante .env, zona America/Mexico_City y español de México.
- CORS limitado a los orígenes locales del portal. Los endpoints futuros requieren autenticación por defecto.
- Dependencias fijadas en requirements.txt y configuración local con Docker Compose.

Es una base de desarrollo. El teléfono, la autenticación del producto, el RBAC, los módulos del rancho, S3 y la sincronización se implementarán según el SRS. La sesión del administrador no representa el flujo de acceso definitivo del móvil.

## Arranque con Docker Desktop

Desde la raíz del repositorio, con Docker Desktop iniciado y contenedores Linux habilitados:

```powershell
Copy-Item .env.example .env
docker compose up --build
```

Si ya tienes .env, consérvalo en vez de sobrescribirlo. Los valores de la plantilla son exclusivamente de desarrollo local.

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
Copy-Item .env.example .env
```

Ajusta DB_HOST, DB_PORT, DB_NAME, DB_USER y DB_PASSWORD en .env a tu PostgreSQL local. Después:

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

## Estructura

```text
accounts/          Usuario extensible, administrador y migración inicial
config/            Configuración, rutas, WSGI y ASGI
core/              Endpoint de estado y sus pruebas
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

El modelo accounts.User se configura desde la primera migración para permitir su evolución sin sustituir después el usuario de Django. Referencia: [usuario propio al iniciar un proyecto](https://docs.djangoproject.com/en/5.2/topics/auth/customizing/#using-a-custom-user-model-when-starting-a-project).

## Integración y límites

### API-010 · Retiro de vínculos y estado de cuenta

El servicio interno `accounts.account_lifecycle.revoke_ranch_link` aplica el retiro de un vínculo de rancho según SRS §§2.2, 2.5, 4.3 y 7.1. Serializa el cambio sobre la fila del rancho en PostgreSQL y registra la fecha de corte, revisión y auditoría en la misma transacción. Solo el dueño oficial puede retirar a un codueño y debe pasar la política de MFA y autenticación reciente de API-008. El servicio conserva al dueño oficial, los demás vínculos y la autoría previa.

El adaptador pendiente debe obtener la sesión viva de API-006, resolver su identidad canónica a la PK de Django y comprobar `members.manage` con el perfil versionado y la concesión efectiva de API-009. Ninguna de esas señales se toma de la petición del cliente. Otros escritores que afecten la propiedad deberán coordinarse con el mismo bloqueo por rancho. La auditoría usa el modelo existente y queda pendiente su integración con API-055.

El backend de Django aplica el estado de cuenta tanto al iniciar sesión como al recuperar al usuario de una sesión. Las sesiones emitidas con la ruta anterior del backend de Django requieren un nuevo inicio. La suspensión global por soporte, la continuidad del último dueño, el cierre de cuenta y el expediente verificable de privacidad requieren sus flujos autorizados y auditables. La cancelación y la disposición de datos personales son trámites distintos. Este servicio no ejecuta supresión ni disociación. Para A-22 y A-23 siguen pendientes las sesiones de API-006, la entrega restringida y el acuse de API-028, y la conservación y purga local por parte del cliente.

[OviWeb](https://github.com/OviApp-UAG/OviWeb) usa un proxy local de /api a este servidor. [OviMobile](https://github.com/OviApp-UAG/OviMobile) consumirá sus contratos por HTTPS. Los clientes no se conectan directamente a PostgreSQL.

En el diseño de producción, API/Gunicorn y DB compartirán una EC2 Linux en contenedores distintos; S3 estará separado. Este Compose es **solo para desarrollo**: no configura AWS, TLS, respaldos, firma de secretos ni una liberación de producción. No publiques el servidor de desarrollo en internet.

La [concurrencia prevista en EC2 — SRS §1.3.1](../OviDocs/requerimientos/REQUERIMIENTOS.md#threads-api-ec2) utiliza Gunicorn WSGI con `gthread`, con perfil inicial propuesto de dos procesos y dos threads por proceso. **OPS-002 (Cloud)** debe incorporar y registrar la configuración en los artefactos de despliegue versionados de este repositorio; **API-004 y las tareas de dominio** comprueban permisos, transacciones, versiones e idempotencia con peticiones concurrentes. OPS-006/OPS-010 ajustan y miden capacidad. No exige crear threads manuales en las vistas.

Estado actual: el `Dockerfile` especifica dos workers sin activar explícitamente `gthread`/threads; `compose.yaml` sustituye ese comando por `runserver` para desarrollo. Esta documentación no modifica esos archivos ni acredita un despliegue multithread en EC2. El perfil debe implementarse y ensayarse en Linux según el SRS, con presupuesto/conexiones/memoria revisados.

Antes de compartir un entorno, genera una clave con python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())", guárdala en DJANGO_SECRET_KEY y configura las credenciales y los hosts de ese entorno. .env queda excluido de Git; nunca lo publiques.

Las reglas de producto están en el [SRS de OviDocs](https://github.com/OviApp-UAG/OviDocs/blob/main/requerimientos/REQUERIMIENTOS.md). Trabaja en una rama por cambio y abre un PR hacia testing conforme al flujo del equipo.
