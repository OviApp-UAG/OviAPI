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

Con las dependencias instaladas y .env configurado:

```powershell
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py test core
docker compose config --quiet
```

Las pruebas de core cubren salud, versionado, paginación y errores sin depender de PostgreSQL. Un resultado ok de /api/health/ indica que el proceso responde, no que PostgreSQL o S3 estén disponibles. Las migraciones y los módulos con datos requieren PostgreSQL en ejecución.

## Contrato de la API

### Versionado

La versión actual se solicita bajo `/api/v1/`. Por ejemplo, `GET /api/v1/health/`
devuelve `{"status": "ok", "service": "OviAPI"}`. La ruta `GET /api/health/`
sigue disponible para los clientes existentes.

### Paginación

Los endpoints que usen las vistas genéricas de lista de DRF devuelven 10 registros
por página. Se solicita la segunda página con `?page=2`. Si se omite el parámetro,
se devuelve la primera página. Una página inválida o fuera de rango devuelve `404`.

Por ejemplo, si una colección futura llamada `recursos` tiene 21 registros,
`GET /api/v1/recursos/?page=3` devolvería:

```json
{
  "count": 21,
  "next": null,
  "previous": "http://127.0.0.1:8000/api/v1/recursos/?page=2",
  "results": [{"id": 21}]
}
```

### Errores

Las respuestas de error incluyen un `code` estable, un `message` legible y
`details` con los errores de validación por campo cuando corresponda.
`GET /api/v2/health/`, por ejemplo, devuelve HTTP `404` con este cuerpo:

```json
{
  "code": "not_found",
  "message": "No se encontró el recurso solicitado.",
  "details": null
}
```

El contrato cubre solicitudes inválidas (`400`), autenticación requerida (`401`),
acceso denegado (`403`), recursos inexistentes (`404`), métodos no permitidos
(`405`) y fallos internos (`500`). El método de autenticación determina si
una solicitud sin credenciales recibe `401` con `WWW-Authenticate` o `403`.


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
```

El modelo accounts.User se configura desde la primera migración para permitir su evolución sin sustituir después el usuario de Django. Referencia: [usuario propio al iniciar un proyecto](https://docs.djangoproject.com/en/5.2/topics/auth/customizing/#using-a-custom-user-model-when-starting-a-project).

## Integración y límites

[OviWeb](https://github.com/OviApp-UAG/OviWeb) usa un proxy local de /api a este servidor. [OviMobile](https://github.com/OviApp-UAG/OviMobile) consumirá sus contratos por HTTPS. Los clientes no se conectan directamente a PostgreSQL.

En el diseño de producción, API/Gunicorn y DB compartirán una EC2 Linux en contenedores distintos; S3 estará separado. Este Compose es **solo para desarrollo**: no configura AWS, TLS, respaldos, firma de secretos ni una liberación de producción. No publiques el servidor de desarrollo en internet.

Antes de compartir un entorno, genera una clave con python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())", guárdala en DJANGO_SECRET_KEY y configura las credenciales y los hosts de ese entorno. .env queda excluido de Git; nunca lo publiques.

Las reglas de producto están en el [SRS de OviDocs](https://github.com/OviApp-UAG/OviDocs/blob/main/requerimientos/REQUERIMIENTOS.md). Trabaja en una rama por cambio y abre un PR hacia testing conforme al flujo del equipo.
