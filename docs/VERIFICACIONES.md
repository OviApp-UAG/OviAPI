# Verificaciones de OviAPI

Qué se comprueba en cada cambio, cómo repetirlo en otro equipo y qué evidencia hay hasta hoy. Corresponde a API-004, a RNF-03 (que otra persona pueda repetirlo sin ayuda del autor), a RNF-07 (integridad e idempotencia) y a la concurrencia definida en el SRS §1.3.1.

Los comandos suponen la raíz del repositorio, las dependencias de `requirements.txt` instaladas y PostgreSQL 17 disponible con las variables `DB_*` de `.env`.

## Resumen

| Comprobación | Dónde corre | Qué demuestra |
|---|---|---|
| Configuración, despliegue y migraciones | Cualquier equipo y CI | La configuración carga, no hay migraciones sin generar y el esquema se construye desde cero y se revierte |
| Pruebas | Cualquier equipo con PostgreSQL y CI | Contratos, transacciones, versiones e higiene de configuración |
| Ensayo de concurrencia, modo `gthread` | Linux, macOS y CI | Peticiones simultáneas bajo Gunicorn con 2 procesos × 2 hilos no mezclan identidad ni duplican hechos |
| Ensayo de concurrencia, modo `hilos` | Cualquier equipo, también Windows | La lógica del ensayo funciona. **No acredita `gthread` ni varios procesos** |

## Una sola orden

```powershell
python tools/verificar.py
```

Corre estos pasos aunque alguno falle y termina con una tabla de resultados:

| Paso | Comando | Notas |
|---|---|---|
| 1. Configuración | `manage.py check` | |
| 2. Configuración de despliegue | `manage.py check --deploy` con `DJANGO_DEBUG=false` y una clave generada al vuelo | Falla solo por errores; las advertencias se listan, no se silencian |
| 3. Migraciones sin generar | `manage.py makemigrations --check --dry-run` | |
| 4. Migraciones desde cero | `migrate` y `migrate --check` sobre una base temporal `<DB_NAME>_migraciones` | La base la crea y la borra el script; nunca usa la de desarrollo |
| 4b. Reversión a cero | `migrate <app> zero` para cada app | Informativo: no cambia el código de salida |
| 5. Pruebas | `manage.py test` con `OVIAPI_RUN_POSTGRES_VERSION_TESTS=1` | Activa las pruebas que por omisión se omiten |
| 6. Concurrencia | `tools/ensayo_concurrencia.py` | Solo con `--concurrencia gthread` o `--concurrencia hilos`; se omite si falló un paso anterior |

Códigos de salida, iguales en `verificar.py` y en `ensayo_concurrencia.py`: `0` todo lo ejecutado pasó; `1` alguna comprobación falló; `2` el entorno no permitió ejecutar (no hay PostgreSQL, no hay Gunicorn, modo no disponible); `64` argumentos incorrectos.

El script nunca imprime valores de variables de entorno. Deja su tabla en `build/evidencia/verificaciones.md` y `.json`.

### Advertencias de despliegue conocidas

Con `DJANGO_DEBUG=false`, `check --deploy` informa cuatro advertencias y ningún error: `security.W004` (falta `SECURE_HSTS_SECONDS`), `security.W008` (`SECURE_SSL_REDIRECT` inactivo), `security.W012` (`SESSION_COOKIE_SECURE` inactivo) y `security.W016` (`CSRF_COOKIE_SECURE` inactivo). Todas dependen de la entrada HTTPS del despliegue, que aún no está definida; corregirlas corresponde a OPS-002. No se silencian: aparecen en cada corrida hasta que se resuelvan.

## Verificación automática en GitHub

`.github/workflows/verificaciones.yml` corre `python tools/verificar.py --concurrencia gthread` en cada Pull Request hacia `testing` o `main`, y a mano desde la pestaña Actions. Usa Ubuntu, Python 3.12 (el del `Dockerfile`), un servicio `postgres:17` y solo acciones oficiales de GitHub. Las credenciales de la base son valores desechables escritos en el propio flujo y la clave de Django se genera en cada corrida; no usa secretos del repositorio. Guarda `build/evidencia/` como artefacto durante 14 días, también cuando la corrida falla.

**Estado:** el flujo todavía no se ha ejecutado en GitHub; su primera corrida será la del Pull Request que lo agrega. La misma orden sí se ejecutó en Docker con Python 3.12 y PostgreSQL 17 (ver «Registro de evidencia»), pero eso no sustituye la corrida en el runner de GitHub. El repositorio es privado y cada corrida consume minutos de Actions de la organización.

### Repetir la corrida de CI en Docker

Gunicorn no corre en Windows. Con Docker Desktop se reproduce lo que hace el flujo, desde la raíz del repositorio en PowerShell:

```powershell
docker network create ovi-ci
docker run -d --name ovi-ci-pg --network ovi-ci -e POSTGRES_DB=oviapp_ci -e POSTGRES_USER=oviapp_ci -e POSTGRES_PASSWORD=oviapp_ci_solo_pruebas postgres:17
$clave = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
docker run --rm --network ovi-ci -v "${PWD}:/app" -w /app -e DB_NAME=oviapp_ci -e DB_USER=oviapp_ci -e DB_PASSWORD=oviapp_ci_solo_pruebas -e DB_HOST=ovi-ci-pg -e DB_PORT=5432 -e DJANGO_DEBUG=false -e DJANGO_SECRET_KEY=$clave python:3.12-slim bash -c "pip install -q --root-user-action=ignore -r requirements.txt && python tools/verificar.py --concurrencia gthread"
docker rm -f ovi-ci-pg
docker network rm ovi-ci
```

Las credenciales son las mismas desechables del flujo y solo existen en ese contenedor. Espera unos segundos entre levantar PostgreSQL y lanzar la verificación. La imagen `python:3.12-slim` no trae git, así que en esta corrida se omiten las 3 pruebas que consultan git (`ReglasGitTests`) y la evidencia no registra el commit; en el runner de GitHub sí hay git.

## Ensayo de concurrencia

```powershell
python tools/ensayo_concurrencia.py --servidor hilos
```

```bash
python tools/ensayo_concurrencia.py --servidor gthread
```

Hoy los componentes con lógica concurrente son servicios, no rutas del producto: el parto atómico e idempotente (`core.services.create_birth_atomic`), el control de versión (`core.versioning.update_versioned`) y las restricciones del esquema. Para ejercitarlos a través del servidor real, el ensayo usa una app propia, `ensayo/`, con rutas bajo `/api/ensayo/` que llaman a esos servicios sin copiarlos.

El script crea una base propia `<DB_NAME>_ensayo`, la migra, carga una base sintética, lanza el servidor, dispara las peticiones, detiene el servidor aunque algo falle y borra la base.

| Modo | Servidor | Alcance |
|---|---|---|
| `gthread` | `gunicorn config.wsgi:application --worker-class gthread --workers 2 --threads 2` | El perfil del SRS §1.3.1. Solo Linux y macOS; en Windows termina con código 2 |
| `hilos` | `wsgiref` multihilo, un solo proceso | Valida la lógica del ensayo en cualquier sistema. Las comprobaciones que necesitan más de un proceso quedan «no ejecutadas en este modo» |

### Qué comprueba

| Comprobación | Casos | Esperado |
|---|---|---|
| Reparto entre procesos e hilos | SRS §1.3.1 | Al menos 2 procesos con al menos 2 hilos cada uno atendieron peticiones. Solo en `gthread` |
| Identidad por petición | A-03 (parte ejecutable) | Con peticiones intercaladas de tres cuentas y dos ranchos, ninguna respuesta trae la cuenta, el rancho ni el `request_id` de otra; `X-Request-ID` igual a `meta.request_id` y sin repetidos |
| Parto de dos crías reenviado | A-06, RNF-07, ADR-005 | 20 envíos simultáneos y 20 más: un parto, dos crías y la misma respuesta |
| Misma operación con otro contenido | A-06, ADR-005 | 409 `IDEMPOTENCY_CONFLICT`, sin filas nuevas |
| Mismo `operation_id` desde otra cuenta | ADR-005 | Un parto propio e independiente: la unicidad es por cuenta |
| Segunda cría inválida a media transacción | A-06, RNF-07 | 400 y cero filas: ni el parto ni la primera cría quedan guardados |
| Ediciones simultáneas del mismo campo | A-24, ADR-005 | Una gana; las demás reciben 409 `VERSION_CONFLICT`; versión final = inicial + 1 |
| Edición de otro campo con versión vieja | A-24, ADR-005 | 409 visible, sin sobrescribir |
| Altas simultáneas con el mismo folio | RF-06, RNF-07 | Una sola fila; las demás reciben 409 |
| Conexiones abiertas | SRS §1.3.1 | No superan lo esperable para los hilos de atención; se registran las muestras |

### Cómo se sabe que el ensayo detecta fallos

El ensayo incluye dos **canarios**: rutas con un defecto sembrado a propósito (`ensayo/canarios.py`), que el ensayo **exige** ver fallar. Si un canario no muestra su defecto, el ensayo termina con código 1 y avisa que perdió capacidad de detección.

| Canario | Defecto | Dónde se manifiesta |
|---|---|---|
| Identidad en variable global | Guarda la cuenta en una variable del módulo en vez de tomarla de la petición | Entre hilos del mismo proceso: ambos modos |
| Alta única con `threading.Lock` | Protege la unicidad con un candado en memoria, sin restricción en la base | Entre procesos: solo en `gthread` |

### Evidencia que genera

Cada corrida escribe en `build/evidencia/` un Markdown y un JSON con fecha y hora de la Ciudad de México, commit, sistema, versiones, comando efectivo del servidor, perfil configurado y observado, `CONN_MAX_AGE`, base sintética, concurrencia de cada comprobación, esperado, observado, defectos y pendientes, más el registro del servidor. No contiene secretos. `build/` no se versiona: copia a `docs/evidencia/` el Markdown de las corridas que deban conservarse.

## Datos y secretos de ensayo fuera de producción

- **La app de ensayo no existe en la configuración normal.** `config.settings` no instala `ensayo` ni monta sus rutas. Solo `config.settings_ensayo` lo hace, y se niega a cargarse si no está `OVIAPI_ENSAYO=1` o si el nombre de la base no termina en `_ensayo`.
- **La autenticación de ensayo no es una sesión.** Identifica a una de tres cuentas sintéticas, sin contraseña utilizable, mediante el encabezado `X-Ensayo-Cuenta`. Solo existe con `settings_ensayo`.
- **La imagen de producción no lleva material de ensayo.** `.dockerignore` excluye `.env`, `build`, `.github`, `tools`, `ensayo`, `config/settings_ensayo.py`, el cargador sintético `load_d4_parto` y los archivos de prueba. En la imagen no se puede correr `manage.py test`; en desarrollo `compose.yaml` monta el repositorio y todo sigue disponible.
- **`core/test_configuracion.py`** falla si alguien rompe estas reglas: un `.env` real versionado, un secreto con formato de credencial en `.env.example`, una variable de `settings.py` sin documentar en la plantilla, una configuración de producción que arranque con clave vacía o de desarrollo, `DEBUG` verdadero por omisión, rutas o apps de ensayo en la configuración normal, o material de ensayo dentro de la imagen. Cada prueba se comprobó rompiendo su regla a propósito.

## Casos pendientes

No se pueden ejecutar todavía y **no cuentan como aprobados**. Cada corrida del ensayo los lista con su motivo.

| Caso | Motivo |
|---|---|
| A-03 completo: elevación propia y consulta del rancho B rechazadas por la API | No existen rutas de negocio con la autenticación del producto ni permisos por ámbito; `Vinculo` solo existe como modelo |
| A-06 por la ruta del producto, con reserva vigente | No existe la ruta de partos del producto ni la de reservas |
| A-06 sin conexión, por `sync/operations/` | No existe esa ruta ni la autorización offline |
| Acuse durable de rechazos y conflictos | Ver «Defectos encontrados», punto 1 |
| Revisión de cuenta, sesión y permisos antes de repetir un acuse | No hay sesión ni permisos del producto que revisar |
| A-24: combinar campos independientes o conservar la propuesta rechazada | `update_versioned` no combina (ADR-005 decide no hacerlo en la primera implementación); conservar la propuesta corresponde a los clientes |
| Reinicio controlado de Gunicorn con peticiones en curso | Requiere el artefacto de despliegue de OPS-002 |
| Configuración efectiva dentro del contenedor | Ver «Defectos encontrados», punto 4 |
| Memoria, CPU y latencias bajo carga | Corresponde a OPS-010; las latencias que registra el ensayo son solo informativas |

## Defectos encontrados en otros componentes

El ensayo y su preparación destaparon estos puntos en código que no es de API-004. No se corrigieron aquí; se registran para sus responsables.

1. **Un parto rechazado no deja acuse durable** (API-002, `core/services.py`, `create_birth_atomic`). El registro de la operación se crea dentro de la misma transacción que el parto, así que un rechazo de negocio lo revierte también. ADR-005 pide conservar el resultado conocido, incluido el rechazo.
2. **Una edición versionada no actualiza `updated_at` ni `updated_by`** (API-003, `core/versioning.py`, `update_versioned`): guarda solo los campos cambiados y `version`.
3. **Código de error fuera del catálogo** (API-002, `core/services.py`): usa `IDENTIFIER_CONFLICT`, que no está en `core/exceptions.py`; además los errores de dominio del parto no tienen traducción a HTTP en `core`.
4. **El contenedor no arranca con el perfil del SRS** (OPS-002): el `Dockerfile` lanza Gunicorn con `--workers 2` y la clase `sync` por omisión, sin `--worker-class gthread` ni `--threads 2`, y `compose.yaml` lo sustituye por `runserver`.
5. **`settings.py` no define tiempo límite de conexión a la base**: con el puerto cerrado, la conexión esperó más de 60 segundos en Windows. `tools/verificar.py` usa un límite propio para su sonda.

## Registro de evidencia

| Fecha (Ciudad de México) | Base del código | Equipo | Comando | Resultado |
|---|---|---|---|---|
| 2026-11-20 23:53 | `f71117e` más los cambios de API-004 aún sin commit | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | Código 0. Configuración y despliegue: pasan, con las 4 advertencias conocidas. Migraciones: sin generar, desde cero y revertidas a cero. Pruebas: 95 ejecutadas, 0 omitidas. Ensayo en modo `hilos`: 11 pasan, 2 no ejecutadas en este modo, 9 pendientes; el canario de variable global mostró su defecto (22 mezclas en 48 peticiones). [Evidencia](evidencia/ensayo_concurrencia_hilos_20261120-235306.md) |
| 2026-11-21 00:42 | La misma, desde una copia limpia de los archivos que irían al commit (sin `.env` ni metadatos de git, por eso la evidencia dice commit `None`) | Docker Desktop sobre WSL 2: `python:3.12-slim` (Python 3.12.16) y `postgres:17` (17.12) | `python tools/verificar.py --concurrencia gthread`, con las variables del flujo de CI | Código 0. Configuración, despliegue y migraciones: pasan. Pruebas: 92 ejecutadas, 3 omitidas (las que consultan git). Ensayo en modo `gthread` con Gunicorn 27.0.1: 13 pasan, 9 pendientes; reparto observado 2 procesos × 2 hilos; máximo 4 conexiones durante la carga y 1 después; los dos canarios mostraron su defecto (20 mezclas en 48 peticiones; una clave duplicada desde procesos distintos). [Evidencia](evidencia/ensayo_concurrencia_gthread_20261121-004217.md) |
| 2026-11-21 00:55 | La misma, montando el repositorio directamente | Igual | Los comandos de «Repetir la corrida de CI en Docker» | Código 0, con el mismo resultado |
| 2026-11-21 00:48 | La misma copia limpia | Imagen construida con el `Dockerfile` y el `.dockerignore` | `docker build` y revisión del contenido | La imagen no contiene `ensayo/`, `tools/`, `config/settings_ensayo.py`, `load_d4_parto.py`, archivos de prueba, `.env`, `build/` ni `.github/`. Corre como usuario `app`. `manage.py check` carga la configuración de producción; `manage.py test` encuentra 0 pruebas; `import ensayo` falla; sin clave y con `DJANGO_DEBUG=false` se niega a arrancar |
| — | — | Ubuntu, Python 3.12 (GitHub Actions) | `python tools/verificar.py --concurrencia gthread` | **Sin ejecutar en GitHub.** Primera corrida: la del Pull Request de API-004 |

Al agregar una fila, anota el commit exacto y si el árbol tenía cambios sin commit; la evidencia del ensayo ya lo incluye.

## Límites de lo comprobado

- **El flujo de GitHub Actions no se ha ejecutado.** El modo `gthread` sí corrió dos veces en Docker con Python 3.12, pero en un contenedor Debian sobre WSL 2, no en el runner de Ubuntu de GitHub.
- El ensayo se ejecutó contra Gunicorn lanzado por el propio script, no contra el contenedor de despliegue: el `Dockerfile` todavía no arranca con `gthread` (ver «Defectos encontrados», punto 4).
- El modo `hilos` usa un servidor distinto del de despliegue: sirve para validar el ensayo, no el servidor.
- En Windows las pruebas corrieron con Python 3.13.7; el proyecto declara 3.12, que es el que usan Docker y CI.
- El ensayo ejercita servicios reales a través de rutas de ensayo, no las rutas del producto, que aún no existen. Cuando existan, cada módulo debe incorporar sus propios ensayos de A-03, A-06 y A-24.
- La imagen Docker se construyó y se revisó a mano una vez; la prueba automática de `.dockerignore` interpreta sus reglas, no construye la imagen.
- No mide capacidad: memoria, CPU y latencias bajo carga corresponden a OPS-010.
