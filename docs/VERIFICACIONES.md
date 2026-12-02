# Verificaciones de OviAPI

Qué se comprueba en cada cambio, cómo repetirlo en otro equipo y qué evidencia hay hasta hoy. Corresponde a API-004, a RNF-03 (que otra persona pueda repetirlo sin ayuda del autor), a RNF-07 (integridad e idempotencia) y a la concurrencia definida en el SRS §1.3.1. Desde API-005 el ensayo de concurrencia también ejercita las rutas reales de registro y verificación de contactos, y desde API-055 la auditoría inmutable (RNF-08).

Los comandos suponen la raíz del repositorio, las dependencias de `requirements.txt` instaladas y PostgreSQL 17 disponible con las variables `DB_*` de `.env`.

## Resumen

| Comprobación | Dónde corre | Qué demuestra |
|---|---|---|
| Configuración, despliegue y migraciones | Cualquier equipo y CI | La configuración carga, no hay migraciones sin generar y el esquema se construye desde cero y se revierte |
| Pruebas | Cualquier equipo con PostgreSQL y CI | Contratos, transacciones, versiones e higiene de configuración |
| Ensayo de concurrencia, modo `gthread` | Linux, macOS y CI | Peticiones simultáneas bajo Gunicorn con 2 procesos × 2 hilos no mezclan identidad ni duplican hechos, y los límites de registro y verificación (API-005) se cumplen entre procesos |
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

**Estado:** el flujo ya corrió en GitHub y pasó en los Pull Requests #69, #70 y #71 (2026-11-21). Desde que `testing` integró el PR #68 actualizado, el ensayo de concurrencia falla ahí por la hora efectiva del parto (ver «Registro de evidencia», 2026-11-23); la corrección va en la rama de API-005. La misma orden se ejecuta también en Docker con Python 3.12 y PostgreSQL 17, que no sustituye la corrida en el runner de GitHub. El repositorio es privado y cada corrida consume minutos de Actions de la organización.

### Repetir la corrida de CI en Docker

Gunicorn no corre en Windows. Con Docker Desktop se reproduce lo que hace el flujo, desde la raíz del repositorio en PowerShell:

```powershell
docker network create ovi-ci
docker run -d --name ovi-ci-pg --network ovi-ci -e POSTGRES_DB=oviapp_ci -e POSTGRES_USER=oviapp_ci -e POSTGRES_PASSWORD=oviapp_ci_solo_pruebas postgres:17
$clave = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
docker run --rm --network ovi-ci -v "${PWD}:/app" -w /app -e DB_NAME=oviapp_ci -e DB_USER=oviapp_ci -e DB_PASSWORD=oviapp_ci_solo_pruebas -e DB_HOST=ovi-ci-pg -e DB_PORT=5432 -e DJANGO_DEBUG=false -e DJANGO_SECRET_KEY=$clave -e PYTHON_DOTENV_DISABLED=1 python:3.12-slim bash -c "pip install -q --root-user-action=ignore -r requirements.txt && python tools/verificar.py --concurrencia gthread"
docker rm -f ovi-ci-pg
docker network rm ovi-ci
```

Las credenciales son las mismas desechables del flujo y solo existen en ese contenedor. Espera unos segundos entre levantar PostgreSQL y lanzar la verificación.

`PYTHON_DOTENV_DISABLED=1` hace que el contenedor se comporte como el runner de GitHub, donde no hay `.env`: al montar el repositorio también entra el `.env` de quien desarrolla, y con `DJANGO_DEBUG=false` su `PRIVACY_NOTICE_VERSION=dev-provisional-0` detiene `manage.py check` desde el paso 1 (`ImproperlyConfigured`, la regla de API-005). El ensayo de concurrencia no depende de esto: sus procesos nunca leen `.env` (ver «Entorno del ensayo»). La imagen `python:3.12-slim` no trae git, así que en esta corrida se omiten las 3 pruebas que consultan git (`ReglasGitTests`) y la evidencia no registra el commit; en el runner de GitHub sí hay git.

## API-011 · Ranchos independientes y codueños

[OviAPI #15](https://github.com/OviApp-UAG/OviAPI/issues/15) implementa el alta
independiente de RF-02 y las reglas de permisos e invitación de RF-04 conforme a
DOC-002 §1.6.4 y DOC-003. Requiere el catálogo y la evaluación de vínculos de
[API-009](https://github.com/OviApp-UAG/OviAPI/pull/75).

| Ruta bajo `/api/v1/` | Comportamiento |
|---|---|
| GET y POST `ranches/` | Listado autorizado y alta atómica de rancho independiente con vínculo OWNER para el custodio oficial. El alta devuelve advertencia genérica `POSSIBLE_RANCH_MATCH` en `meta.warnings` si coincide por UPP o nombre y ubicación. |
| GET y PATCH `ranches/{ranch_id}/` | Detalle según permisos y edición por dueño. Datos precisos y el ID del custodio se reservan al permiso de administración. Cambiar la zona requiere motivo. |
| GET `ranches/{ranch_id}/members/` y POST `ranches/{ranch_id}/members/{id}/revoke/` | Consulta de vínculos y retiro de codueño por el titular oficial, conservando autoría, motivo, fecha y auditoría. |
| GET y POST `ranches/{ranch_id}/invitations/` | Invitaciones internas OWNER con permisos dentro del límite del emisor. La vigencia es de siete días. |
| POST `ranches/{ranch_id}/invitations/{id}/cancel/` y `resend/` | El emisor vigente cancela y un dueño autorizado puede reenviar con nueva vigencia. |
| GET `invitations/` y POST `invitations/{id}/accept/` y `reject/` | Bandeja de teléfono verificado. La aceptación comprueba la autoridad vigente del emisor y devuelve `invitation` y `membership`. |

Las escrituras incluyen `operation_id`; las transiciones y ediciones incluyen
`base_version`. Se conserva el resultado de un reintento autorizado. La migración
`core.0004_ranch_owner_lifecycle` también calcula las claves de coincidencia de
los ranchos preexistentes. Las invitaciones quedan ligadas a la cuenta cuando
se conoce el destinatario verificado.

Con API-009 integrado y una conexión de desarrollo a PostgreSQL:

```bash
python manage.py makemigrations --check --dry-run
python manage.py test apps.ranches.test_api --noinput
```

Las pruebas cubren el alta independiente de A-02, el aislamiento de A-03,
altas concurrentes, reintentos, vigencia y retiro. Usan sesiones de Django,
vistas reales y PostgreSQL. El inicio de sesión de producto y el trámite de
afiliación pertenecen a sus respectivas entregas.

## API-006 · Sesiones y bloqueo por inactividad

Las rutas del producto aceptan Ovi JWT con comprobación de cuenta y sesión central;
una cookie de sesión Django del administrador no permite consultar ranchos ni evitar
la revocación de `auth/logout-all/`.

Las consultas, sondeos y renovaciones WEB no reinician la actividad. El cliente
comunica interacción explícita mediante `POST /api/v1/auth/activity/` con cuerpo
vacío, Bearer, refresh actual de la misma sesión y CSRF. La señal usa el reloj
del servidor; no desbloquea una sesión ni concede autenticación reciente.
El portal debe emitirla únicamente ante interacción del usuario, nunca desde
tareas de fondo. El contrato de integración se detalla en el README.

`apps.accounts.test_sessions` cubre cookies antiguas, bloqueo a los 30 minutos
con sondeo y renovación automáticos, actividad explícita, CSRF, cookie ajena o
consumida, y la carrera entre actividad y renovación sobre PostgreSQL. Las
mutaciones de sesión bloquean usuario, sesión y token en ese orden.
`accounts.0009_merge_sessions_and_accreditation` une las dos ramas de migraciones
sin eliminar sesiones ni acreditaciones.

La verificación reproducible es `python tools/verificar.py --concurrencia hilos`
con PostgreSQL de pruebas. El modo `gthread` sigue requiriendo Linux/macOS y no
queda acreditado por una ejecución con hilos en Windows.

## API-020 · Evidencias privadas y archivos pendientes

[OviAPI #25](https://github.com/OviApp-UAG/OviAPI/issues/25) implementa las rutas `files/` de
DOC-002 §1.6.12 conforme a ADR-006: carga `multipart` de JPEG, PNG y WebP reales de hasta
5,000,000 bytes, consulta y enlace temporal de S3 de máximo 300 segundos. El detalle está en
el README, «API-020: evidencias privadas y archivos pendientes».

```bash
python manage.py makemigrations --check --dry-run
python manage.py test apps.storage --noinput
```

`apps/storage/test_evidencias.py` corre contra PostgreSQL con las vistas reales y sesiones
JWT. El almacén es `AlmacenMemoria`, que imita la escritura condicional y las versiones de S3
y permite provocar fallos; `AlmacenS3` se comprueba contra el modelo de servicio de botocore.
**Ninguna prueba toca un bucket real.**

| Comprobación | Casos | Esperado |
|---|---|---|
| Foto de parto fallida y después agregada | A-12, RF-06, REGLAS 3.5, RNF-07 | Con el almacén caído: 503 con `Retry-After`, archivo `UPLOADING`, las dos crías siguen `EVIDENCE_PENDING` con la misma versión y no hay acuse. Al reintentar la misma petición: 201, las mismas dos crías `COMPLETE`, un vínculo con el parto, ningún parto ni animal nuevo. Repetirla otra vez devuelve lo mismo sin otra escritura |
| Compra pendiente de evidencia | A-12, RF-05, REGLAS 5.1 | Ficha `PROVISIONAL` con faltante `evidence_ids`; al subir la foto, faltante `RESOLVED`, ficha `COMPLETE`, versión +1, misma ficha y estancia |
| No se fuerza `COMPLETE` | DOC-003 §1.7.13 | Con otro faltante pendiente la ficha sigue `PROVISIONAL`; una foto `ANIMAL` no completa una cría pendiente de la evidencia del parto |
| Bytes guardados y respuesta perdida; fallo de la base al confirmar | ADR-006, RNF-07 | Archivo `UPLOADING` con su objeto; el reintento adopta el objeto sin reescribirlo: 1 escritura, 1 vínculo |
| Objeto previo que no es de esta carga | ADR-006 | 503; el objeto no se adopta ni se sobrescribe y el archivo sigue `UPLOADING` |
| Ocho envíos simultáneos de la misma carga | ADR-005, ADR-006, RNF-07 | Ocho 201 idénticos; 1 archivo, 1 objeto, 1 vínculo, 1 acuse, 2 eventos `LINK_EVIDENCE` de ficha |
| Tres fotos distintas del mismo parto a la vez | RNF-07 | Tres 201; cada cría queda con 3 evidencias y su versión sube exactamente 3 |
| Límite exacto | ADR-006 | 5,000,000 bytes: 201. 5,000,001: 413 sin archivo ni acuse. Petición muy grande: 413 por `Content-Length` |
| Tipo falso | ADR-006, REGLAS 6.2 | GIF, PDF, SVG, HTML, ejecutable y texto enviados como `foto.jpg`/`image/jpeg`: 415, archivo `REJECTED`, acuse rechazado; repetir da 415; el mismo `file_id` con otros bytes da 409 |
| Contenido ilegible, huella incorrecta y dimensiones excesivas | ADR-006 | 400 `VALIDATION_ERROR` en `file` o en `sha256`; nada se escribe en el almacén; la ficha sigue pendiente. El acuse rechazado conserva código, mensaje e incidencias |
| Fallo técnico al procesar | ADR-005, ADR-006 | Falta de memoria o error al reescribir: 500 sin archivo ni acuse; la misma identidad se acepta después |
| Ubicación eliminada | ADR-006, REGLAS 6.2 | El JPEG de entrada trae GPS, marca y orientación EXIF; el objeto guardado no tiene EXIF ni la marca, conserva los píxeles ya orientados y su huella difiere de la de entrada. Igual con textos de PNG y EXIF de WebP |
| Identidad repetida | ADR-005, ADR-006 | Mismo `file_id` y contenido con otra operación: mismo archivo, sin otro vínculo. Otros bytes, otro registro, otro propósito u otra operación reutilizada: 409 `IDEMPOTENCY_CONFLICT` |
| Otro rancho | RNF-02, A-03 | Consultar o pedir el enlace de un archivo ajeno, y cargar sobre un registro ajeno, devuelven el mismo 404 que uno inexistente, sin dejar filas ni emitir enlaces. Cargar a un registro propio con un `file_id` ajeno devuelve 409 `IDEMPOTENCY_CONFLICT` y el archivo sigue siendo de su rancho |
| Traslado y anulación de la estancia | RNF-02, ADR-006 | Tras el traslado, el origen conserva la consulta y el destino recibe 404 de la evidencia cargada en el origen; la evidencia nueva solo se adjunta en el destino; con la estancia de origen anulada, el origen recibe 404 |
| Permiso del registro y su retiro | RNF-02, ADR-006 | Con `birth.read` se consulta y se obtiene enlace pero no se adjunta (403); sin `birth.read`, 403; con el vínculo revocado, 404 y ningún enlace nuevo. Una carga en curso solo la ve su autor |
| Enlace temporal | REGLAS 6.2, ADR-006 | `url`, `expires_at`, `file_id`, `version`; vigencia de 300 s; `Cache-Control: no-store`; firmado con la versión confirmada del objeto; no cambia la versión del archivo |
| Respuestas sin ubicación | Issue #25, DOC-003 §1.7 | Ni la carga ni la consulta ni la auditoría contienen la clave del objeto o la versión de S3 |
| Restricciones y disparador | DOC-003 §1.7.13 | SQL directo no puede cambiar la clave, la huella de entrada, el propósito ni la identidad; ni reescribir o borrar un archivo `AVAILABLE`; un vínculo sin destino o con dos se rechaza |
| `AlmacenS3` | ADR-006 | `put_object` con `IfNoneMatch='*'`, `ChecksumSHA256`, metadato de entrada y `CacheControl: private`; 412 y 409 condicionales no sobrescriben; `head_object` con `ChecksumMode`; URL SigV4 con `versionId` y `X-Amz-Expires` de 300 aunque se pidan 900 |
| Configuración | ADR-006 | `EVIDENCE_URL_TTL_SECONDS` fuera de 1–300 y el almacén de pruebas impiden arrancar; sin almacén, 503 y ficha pendiente |

### Cómo se sabe que estas pruebas detectan fallos

El 2026-11-30, sobre `9ec722f`, se quitó un control a la vez en el árbol de trabajo (cada
archivo se restauró enseguida) y se corrió `manage.py test apps.storage`. Los 30 casos
terminaron con código 1:

| Control quitado | Pruebas que fallan |
|---|---|
| Comprobación del objeto previo (entrada, huella y versión) | Bucket sin versionado; objeto previo de otra entrada (2 fallas) |
| Permiso de consulta del registro asociado | Otro rancho; permiso y su retiro; traslado (3) |
| Permiso de adjuntar sobre el rancho del parto | Otro rancho; permiso y su retiro (2) |
| Carga sin vínculo visible solo para su autor | Carga en curso (1) |
| Reescritura sin metadatos (se guarda lo recibido) | Ubicación eliminada; metadatos de PNG y WebP; fallo técnico (5) |
| Orientación aplicada a los píxeles | Ubicación eliminada (1) |
| Tablas de cuantización del JPEG original | JPEG ya comprimido no se infla (3 subpruebas) |
| Fallo técnico separado del rechazo de contenido | Fallo técnico no durable (2) |
| Firma de tipo admitido | Tipo falso; rechazos (7) |
| Límite explícito de píxeles | Dimensiones excesivas, por la ruta y en el módulo (1 falla y 2 errores) |
| Registro todavía en el rancho del archivo | Traslado y anulación de la estancia (1) |
| Acuse propio de otra operación sobre una carga rechazada | Tipo falso (6 errores) |
| Región obligatoria para firmar | Configuración de S3 (1) |
| Límite de 5,000,000 bytes | Límite exacto (1 error) |
| Rechazo de campos repetidos | Petición estricta (1) |
| Comparación de la huella declarada | Huella incorrecta (1 error) |
| Identidad de la carga (mismo `file_id`, otro contenido) | Tipo falso, tramo de corrección con el mismo `file_id` (1) |
| Huella de la operación (misma `operation_id`, otro contenido) | Identidad repetida (1 error) |
| Completitud calculada (se fuerza `COMPLETE`) | Otros faltantes (1) |
| Evidencia de parto exigida para la cría pendiente | Foto de ficha no sustituye la del parto (1) |
| Registro vigente (parto anulado) | Parto anulado; repetición tras anular (1 falla y 1 error) |
| Enlace solo para archivo disponible y vinculado | Tipo falso; carga en curso (7) |
| `Cache-Control: no-store` del enlace | Enlace temporal (1 error) |
| Tope de 300 s al firmar | URL firmada de `AlmacenS3` (1) |
| Versión del objeto en el enlace | URL firmada de `AlmacenS3` (3 errores) |
| Escritura condicional `If-None-Match` | `put_object` contra el modelo de botocore (1 error) |
| Tope de 300 s en la configuración | Vigencia de enlaces (1) |
| Almacén de pruebas rechazado por configuración | Configuración (1) |
| Disparador de inmutabilidad (quitado de la migración) | Clave e identidad; archivo disponible (11) |
| Estado `AVAILABLE` exigido en `evidence_ids` | Alta con archivo en carga (1) |

## API-038 · Configurar y confirmar destetes parciales/totales

[OviAPI #50](https://github.com/OviApp-UAG/OviAPI/issues/50) agrega `weaning-settings/`
(consulta, vista previa y aplicación), `GET weanings/` y `confirm_weaning` (DOC-002 §1.6.7;
RF-08, RF-11, RF-15; REGLAS 5.3 y 6.4). El detalle está en el README, «API-038: configurar y
confirmar destetes parciales/totales». Migración nueva: `core.0027_weaning_reference_config`.

```bash
python manage.py makemigrations --check --dry-run
python manage.py test apps.animals.test_destete_config --noinput
```

| Comprobación | Casos | Esperado |
|---|---|---|
| Referencia inicial | RF-11, REGLAS 6.4, ADR-008 | 75 días, versión 1, `inicial: true`; el `GET` no crea filas, operaciones ni auditoría; fecha prevista = nacimiento + 75 |
| Vista previa | RF-11 | 201 con la cría lactante activa y sus fechas actual y nueva; no lista destetadas, muertas, mortinatas ni compradas; no crea versión ni cambia fechas |
| Entrada de la vista previa | DOC-002 §1.6.2 | 0, 3,000,000 (fecha no representable), texto, booleano como texto o motivo corto: 400 sin vista previa |
| Nacimientos futuros | REGLAS 6.4 | Sin confirmar, las existentes (también la nacida hoy) conservan 75; un nacimiento registrado después usa 60; historial `[2, 1]` |
| Existentes por confirmación | REGLAS 6.4 | Con `aplicar_existentes` la lactante pasa a 90; el destete ya hecho conserva fecha, detalle y referencia; nadie queda destetado por aplicar |
| Revalidación | DOC-002 apply, ADR-005 | `preview_version` distinta: `VERSION_CONFLICT`; una cría destetada tras la vista previa: `STATE_CONFLICT` sin versión nueva; configuración que avanzó: `VERSION_CONFLICT` |
| Idempotencia | ADR-005 | Repetir con el mismo `operation_id`: mismo cuerpo, una versión; otra operación sobre la vista aplicada: `STATE_CONFLICT` (versión 2) o `VERSION_CONFLICT` (versión 1); mismo `operation_id` con otro contenido: `IDEMPOTENCY_CONFLICT` |
| Vista previa idempotente | ADR-005 | Mismo `operation_id`: mismo cuerpo y una sola fila; otro contenido: `IDEMPOTENCY_CONFLICT`; los mismos días que la vigente se admiten |
| Existentes fuera de alcance | REGLAS 6.4 | Una cría destetada en otro rancho antes de llegar y una de un parto anulado no se listan y confirmarlas da 409 |
| Concesión y ámbito | ADR-004, REGLAS 2.3 | Trabajador lee la referencia y recibe 403 al previsualizar o aplicar; dueño de otro rancho: 404; vista previa ajena: 404 y sigue `PENDING` |
| Destete parcial y luego total | A-16, RF-11 | Solo la cría elegida pasa a `REARING`; la madre sigue `NURSING` y pasa a `ENDED_BY_WEANING` con la segunda |
| Crías que ya no están | REGLAS 5.3 | Con una muerta, destetar la otra finaliza el ciclo; destetar la muerta: 409 |
| Todas muertas | REGLAS 5.3, MODELO lactancia | `NO_ACTIVE_OFFSPRING_REVIEW` sin ningún destete |
| Fecha efectiva | FechaEvento, RF-11 | Futura: 400; anterior al nacimiento: 400; animal extraviado en esa fecha: 409; ninguna crea hecho ni medición |
| Doble destete | ADR-005, RF-11 | Un segundo destete con fecha anterior al primero: 409 |
| Lote con un miembro inválido | ADR-005 | Cría + animal comprado sin nacimiento: 409 y nada registrado; versión intacta |
| Falla dentro del registro | ADR-005 | Segunda cría con corral inexistente cuando la primera ya se registró: 404 y nada queda, también llamando a `confirm_weaning` sin `write_operation` |
| Salida y concesión | ADR-004 | Cría vendida antes de la fecha: 404; sin `animal.capture`: 403; nada registrado |
| Versión y otro rancho | ADR-004 | Versión desactualizada: 409; cría de otro rancho: 404 |
| Detalle y consulta | DOC-002 Evento, ADR-008 | Peso 21.40 enlazado, `corral_id` y referencia 75; `GET` filtra por animal y fechas, rango invertido o parámetro desconocido: 400; no escribe |
| Destete por la ruta existente | DOC-002 Evento | `POST weanings/` con parámetro de consulta: 400 como antes; sin él, 201; el `GET` lo muestra sin detalle, con su peso identificado, fecha prevista calculada y sin corral inventado |
| Peso solo con lectura de mediciones | REGLAS 2.3 | Sin `measurement.read` el evento no trae `peso_kg` ni `sin_peso_motivo`; otro rancho: 404 o lista vacía |
| La captura existente no cambia | — | La ruta resuelve a `WeaningRecordsView` y su `post` es el de `WeaningsView` |

**Cómo se sabe que estas pruebas detectan fallos.** Se rompió un control a la vez en
`apps/animals/weaning_config.py` (el archivo se restauró enseguida) y se corrió
`manage.py test apps.animals.test_destete_config`. Catorce de los quince casos terminaron con
código 1; el restante quedó cubierto por otro control (se explica en su fila):

| Control quitado | Pruebas que fallan |
|---|---|
| Otro destete solo se busca hasta la fecha | Doble destete (1) |
| Fecha anterior al nacimiento aceptada | Fecha efectiva (1) |
| Sin exigir nacimiento vivo registrado | Lote con un miembro inválido; existentes fuera de alcance (2) |
| Sin comprobar que esté activo en la fecha | Fecha efectiva (1) |
| Aplicar sin revalidar las crías | Revalidación (1) |
| Aplicar sin comprobar la configuración base | Revalidación (1) |
| Aplicar sin comprobar `preview_version` | Revalidación; idempotencia (2) |
| Sin conservar la referencia de existentes | Nacimientos futuros (1) |
| Configurar con `animal.capture` | Concesión y ámbito (1) |
| Peso visible sin `measurement.read` | Peso solo con lectura (1) |
| Vista previa con crías destetadas en la estancia actual | Ninguna, código 0: la búsqueda de destetes en cualquier estancia (fila siguiente) también las excluye |
| Existentes con destete en otra estancia | Existentes fuera de alcance (1) |
| `confirm_weaning` sin transacción propia | Confirmación directa todo o nada (1) |
| `POST` de la ruta acepta parámetros de consulta | Destete por la ruta existente (1) |
| Peso de un destete sin detalle no se enlaza | Destete por la ruta existente (1) |

## Ensayo de concurrencia

```powershell
python tools/ensayo_concurrencia.py --servidor hilos
```

```bash
python tools/ensayo_concurrencia.py --servidor gthread
```

El ensayo de concurrencia cubre el parto atómico e idempotente (`apps.reproduction.services.create_birth_atomic`), el control de versión (`apps.core.versioning.update_versioned`) y las restricciones del esquema. Para ejercitarlos a través del servidor real, el ensayo usa una app propia, `ensayo/`, con rutas bajo `/api/ensayo/` que llaman a esos servicios sin copiarlos.

API-005 sí tiene rutas del producto, y el ensayo las usa tal cual: `POST /api/v1/auth/register/`, `/api/v1/auth/phone-verifications/`, `/api/v1/auth/email-verifications/` y `/api/v1/auth/verifications/{id}/confirm/`, con las vistas, serializadores, servicios y middleware reales. Solo cambian, y solo con `config.settings_ensayo`, tres piezas de alrededor (ver «Datos y secretos de ensayo fuera de producción»): la autenticación de las rutas de verificación, la entrega de códigos y un encabezado con el proceso que atendió.

El script crea una base propia `<DB_NAME>_ensayo`, la migra, carga una base sintética, lanza el servidor, comprueba que el servidor cargó la configuración de API-005 del ensayo, dispara las peticiones, detiene el servidor aunque algo falle y borra la base.

### Entorno del ensayo

El resultado no depende del `.env` de quien desarrolla, del entorno heredado ni de CI:

- Ningún proceso del ensayo (`manage.py migrate`, `cargar_ensayo` y el servidor) lee `.env`: reciben `PYTHON_DOTENV_DISABLED=1`, que python-dotenv respeta.
- Reciben fijas **todas** las variables que lee `config/settings.py` (`ENTORNO_ENSAYO` en `tools/ensayo_concurrencia.py`; `ensayo/tests.py` lo comprueba con el mismo análisis del código que usa `core/test_configuracion.py`). No se heredan variables `DJANGO_*`, `DB_*` ni `OVIAPI_*` del entorno.
- Las de API-005 son propias del ensayo: `PRIVACY_NOTICE_VERSION=ensayo-aviso-qa-1` (sin el prefijo `dev-`, que se rechaza con `DJANGO_DEBUG=false`), `VERIFICATION_DELIVERY_BACKEND=ensayo.entrega.EntregaEnsayo`, `REGISTRATION_RATE_LIMIT_PER_HOUR=5`, límites por destino 60 s / 5 por hora / 10 por día y `TRUSTED_PROXY_COUNT=1`.
- Las `DB_*` las pasa el conductor explícitamente. Las toma del entorno y, solo las que falten, del `.env` local (sin cargar el resto del archivo en el entorno). Así en Windows basta el `.env` de siempre y en CI o Docker bastan las variables `-e`.
- Antes de empezar, el conductor lee la configuración efectiva en `/api/ensayo/configuracion/` y se detiene si no es la esperada. La evidencia la registra.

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

Comprobaciones de API-005 contra las rutas reales de `auth/`. Cada una usa cuentas, destinos y orígenes propios (direcciones de documentación 192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24 y 2001:db8::/32, enviadas en `X-Forwarded-For` con `TRUSTED_PROXY_COUNT=1`), para que los límites por hora y por destino de una no contaminen a otra; el orden es fijo. Las ráfagas se liberan a la vez con una barrera y corren en ambos modos.

| Comprobación | Casos | Concurrencia | Esperado |
|---|---|---|---|
| Registro: límite por origen exacto | RF-01, regla 2.5 | 12 altas simultáneas desde un mismo IPv4, contactos distintos | Exactamente 5 HTTP 201 con identificadores distintos y 7 HTTP 429 `RATE_LIMITED` con `Retry-After`; 5 cuentas en base |
| Registro: límite por red IPv6 /64 | RF-01, regla 2.5 | 12 altas simultáneas desde 12 direcciones de la misma /64; después 1 desde otra /64 | Igual que la anterior; el alta desde otra /64 recibe 201 |
| Registros con el mismo teléfono y correo | RF-01, reglas 2.1 y 2.5 | 8 altas simultáneas, mismo contacto, 8 orígenes | 8 HTTP 201, cuentas distintas, misma forma de respuesta, contacto sin verificar; ninguna respuesta dice que el contacto existe; 8 cuentas en base |
| Solicitud de código: intervalo de 60 s por cuenta y canal | Regla 2.5 | 8 solicitudes simultáneas de la misma cuenta y canal, 8 orígenes | Exactamente 1 HTTP 202 (sin código ni destinatario) y 7 HTTP 429 con `Retry-After`; 1 código entregado; después el correo de la misma cuenta recibe 202 |
| Solicitud de código: límite por destino | Regla 2.5 | 8 cuentas que declaran el mismo teléfono, 8 orígenes, a la vez | Exactamente 1 HTTP 202 y 7 HTTP 429; 1 código entregado a ese destino |
| Solicitud de código: 5 por hora por origen | Regla 2.5 | 8 cuentas con teléfonos distintos desde un mismo origen, a la vez | Exactamente 5 HTTP 202 y 3 HTTP 429; 5 códigos entregados |
| Confirmación simultánea con el código correcto | RF-01, regla 2.5, RNF-07 | 10 confirmaciones simultáneas del mismo desafío | Exactamente 1 HTTP 200 y 9 HTTP 400 `VALIDATION_ERROR` idénticos; contacto verificado una vez: `version` +1 y 1 auditoría `PHONE_VERIFIED` |
| Tope de 5 intentos | Regla 2.5, RNF-07 | 12 confirmaciones incorrectas simultáneas (canal correo); después 1 con el código correcto | Las 13 son HTTP 400 con la misma respuesta; 5 intentos registrados, desafío `LOCKED`, correo sin verificar |
| Mismo teléfono en disputa | RF-01, regla 2.5, RNF-07 | 2 cuentas con desafío vigente para el mismo teléfono, 4 confirmaciones correctas de cada una, a la vez | Ninguna 5xx; exactamente una 200 y exactamente una `409 STATE_CONFLICT` sin detalles, de cuentas distintas; el resto 400. Al final solo la cuenta de la 200 lo tiene verificado (`version` 2, 1 auditoría `PHONE_VERIFIED`); la otra queda sin cambios (`version` 1) con 1 auditoría `PHONE_VERIFICATION_WITHHELD`; ninguna auditoría de retiro |
| Respuestas de `auth/` en todo el bloque | RF-01, ADR-004, DOC-002 §1.6 | Las 93 respuestas del bloque | Ninguna 5xx ni error de transporte; todas con `Cache-Control: no-store`; `X-Request-ID` = `meta.request_id` sin repetidos; todo 429 con `Retry-After` |
| Reparto de las ráfagas de `auth/` | SRS §1.3.1 | Las 9 ráfagas | En `gthread`, cada ráfaga atendida por los 2 procesos (si no, la ráfaga no demostró nada entre procesos y falla). En `hilos`: no ejecutada en este modo |

Comprobaciones de API-055 (auditoría inmutable), sobre los mismos servicios reales. La ruta de ensayo de edición versionada pasa a `update_versioned` un contexto de auditoría armado por el servidor (actor de la petición, ámbito del rancho y `request_id`), igual que lo hará una ruta del producto. Corren en ambos modos.

| Comprobación | Casos | Concurrencia | Esperado |
|---|---|---|---|
| Auditoría del parto reenviado | RNF-08, RNF-07, A-06 | Los 20 + 20 envíos simultáneos, los 10 con otro contenido y el reenvío del parto A-06 | Exactamente 1 evento `BIRTH_CREATED` del parto, versión null → 1, con la operación, la cuenta que capturó y el motivo que escribió (sin texto automático), y la misma fecha y hora efectivas que el parto en la base: el instante enviado (`2026-11-10T18:00:00Z`), nunca una hora completada |
| UPDATE y DELETE de auditoría desde el servidor | RNF-08, RF-19 | Secuencial, en el proceso del servidor (`POST /api/ensayo/auditoria/inmutable/`) sobre el evento anterior | `UPDATE` y `DELETE` por SQL rechazados por el disparador (SQLSTATE `42501`); `save()`, `delete()` y `update()`/`delete()` del queryset rechazados por el modelo; la fila completa idéntica y sigue habiendo 1 evento. Cada intento corre en su propia transacción y se confirmaría si la base lo aceptara |
| Auditoría de ediciones simultáneas del mismo campo | RNF-08, RF-19, A-24 | Las 8 ediciones simultáneas de A-24 | Exactamente 1 evento `UPDATE` con versión 1 → 2, el cambio `observations` del ganador, su cuenta, el ámbito del rancho y el `request_id`; sin motivo inventado |

Además, una fila **INFORMATIVA** (no pasa ni falla): «Privilegios de la cuenta de base de datos sobre la auditoría» registra si la cuenta del ensayo es superusuario, dueña de `core_auditoria` o de sus funciones, o tiene `TRUNCATE`. Con cualquiera de ellos la inmutabilidad se puede saltar (ver README, «API-055», «Lo que no impide»); en desarrollo y en CI hoy es así, y corregirlo es tarea de OPS.

La lectura de la auditoría en el ensayo usa su ruta propia (`/api/ensayo/conteos/?auditoria_recurso=<uuid>`): las rutas del producto `R/audit-events/` y `A/history/` no existen (ver «Casos pendientes»).

El segundo desafío del teléfono en disputa debe esperar el intervalo de 60 s por destino; para no alargar la corrida, el primero se pide al empezar el ensayo y el conductor solo espera lo que falte. Los códigos los genera el servicio real; el conductor los lee del buzón de ensayo (ver abajo).

### Cómo se sabe que el ensayo detecta fallos

El ensayo incluye dos **canarios**: rutas con un defecto sembrado a propósito (`ensayo/canarios.py`), que el ensayo **exige** ver fallar. Si un canario no muestra su defecto, el ensayo termina con código 1 y avisa que perdió capacidad de detección.

| Canario | Defecto | Dónde se manifiesta |
|---|---|---|
| Identidad en variable global | Guarda la cuenta en una variable del módulo en vez de tomarla de la petición | Entre hilos del mismo proceso: ambos modos |
| Alta única con `threading.Lock` | Protege la unicidad con un candado en memoria, sin restricción en la base | Entre procesos: solo en `gthread` |

Para las comprobaciones de API-005 no hay canario permanente: se probó su capacidad de detección rompiendo a propósito controles de `accounts/services.py` en una copia del árbol (el repositorio no se modificó) y corriendo el ensayo en `gthread` en Docker el 2026-11-21 (la fila del bloqueo del destino al confirmar se repitió el 2026-11-23):

| Control quitado | Resultado del ensayo |
|---|---|
| Bloqueo consultivo del origen en `register_account` y bloqueo consultivo del destino en `request_challenge` | Código 1. Registro por origen: 8 HTTP 201 y 4 HTTP 429, 8 cuentas en base (se esperaban 5). Registro IPv6 /64: igual, 8 de 5. Límite por destino: 4 HTTP 202 y 4 códigos entregados al mismo destino (se esperaba 1). Las demás pasaron |
| Bloqueo consultivo del destino en `_confirm` (repetido el 2026-11-23 con la política de conservar el contacto) | Código 1. Mismo teléfono en disputa: 1 HTTP 200 y **2** `409 STATE_CONFLICT` de la otra cuenta (se esperaba 1). Sin el bloqueo las dos confirmaciones consultan a los titulares antes de que la otra confirme; la segunda choca con `uniq_verified_phone` (409, se revierte y su código sigue vigente) y su siguiente intento vuelve a recibir 409. La primera cuenta conservó el contacto: la restricción de la base lo sostiene. Las demás pasaron |
| Solo el `select_for_update` del desafío en `_confirm` (probado el 2026-11-21 con la política anterior; no se repitió) | **Código 0: no se detecta.** Con un mismo desafío, todas las confirmaciones bloquean antes la fila de la cuenta dueña y el bloqueo del destino, así que el bloqueo del desafío es redundante hoy. Si alguna vez se quitan los otros dos, ese bloqueo pasa a ser el único y el ensayo debería repetirse |

Para API-055 se hizo lo mismo el 2026-11-21, en una copia del árbol (el repositorio no se modificó), en Windows con PostgreSQL 17 local. Cada fila quita un control y anota qué detectó; con el control en su lugar todo pasa.

| Control quitado | `core/test_audit.py` (y `ensayo/tests.py` donde se indica) |
|---|---|
| Disparador que rechaza `UPDATE`/`DELETE` | Código 1: 9 fallas y 1 error (SQL directo, disparadores instalados, rastro de corrección, permiso y anulación, migración); `ensayo/tests.py`: falla la ruta de inmutabilidad |
| Disparador que fija `recorded_at` | Código 1: 2 fallas (`recorded_at` y disparadores instalados) |
| Las 11 restricciones `CHECK` de la tabla | Código 1: 20 fallas y 1 error, al menos una por cada restricción (actor, metadatos, versiones, acción, ámbito, tipo, motivo, lista de cambios, versión fija, compensación) |
| Índice único por operación | Código 1: 1 falla |
| Bloqueo de `update()` del queryset | Código 1: 4 errores |
| Bloqueo de `save()` sobre un registro existente | Código 1: 3 errores |
| Criterio de campo sensible | Código 1: 33 fallas (criterio y secretos presentes en lo guardado) |
| Sustitución de binarios por tamaño y huella | Código 1: 1 falla |
| `set_rollback` cuando la auditoría falla | Código 1: 1 falla (el hecho quedaba confirmado sin rastro) |
| Exigir transacción | Código 1: 1 falla |
| Un evento por operación en el servicio | Código 1: 1 error (la base lo rechaza con `IntegrityError`) |
| Acciones que exigen motivo | Código 1: 1 falla y 2 errores |
| Escritura de la auditoría en `update_versioned` | Código 1: 1 falla y 4 errores (incluida la concurrencia con hilos) |
| Paso de datos de la migración | Código 1: 4 errores (la migración no puede crear las restricciones sobre filas previas) |
| Auditoría no registrada en el administrador | Código 1: 1 falla |
| Motivo automático «Registro de parto» restaurado | Código 1: 1 falla en `core/test_audit.py`. `ensayo/tests.py` no lo detecta porque su parto sí trae motivo |

Y en el ensayo de concurrencia en modo `hilos`, con tres controles quitados a la vez (disparador de inmutabilidad, escritura de auditoría en `update_versioned` y el motivo escrito del parto): código 1, exactamente con las 3 comprobaciones de API-055 en FALLÓ («UPDATE y DELETE… rechazados 0/6; intacta = False», «0 eventos UPDATE» y el motivo del parto); las otras 21 pasaron.

Tras la revisión independiente de API-055 se repitió con los controles nuevos (2026-11-21, misma forma: copia del árbol, Windows, PostgreSQL 17, `manage.py test core.test_audit`). Los 22 casos terminaron con código 1:

| Control quitado | Lo detectó |
|---|---|
| Redacción de llaves sensibles anidadas | Secretos anidados (1 error: la `CHECK` de secretos de la base también lo rechaza) |
| Huella HMAC (sustituida por SHA-256 simple) | Huella con clave del servidor (1) |
| `ENABLE ALWAYS` del disparador de inmutabilidad | Modo réplica (1) |
| Disparador de inmutabilidad y su `ENABLE ALWAYS` | 12 fallas y 1 error (SQL directo y upsert, réplica, rastro de corrección, permiso, resolución y anulación, migración) |
| Recorte del motivo en el paso de datos de la migración | Migración con filas previas (y, en cascada, las pruebas transaccionales siguientes) |
| `CHECK` del motivo con `[[:space:]]` (sustituida por solo espacio) | Motivo con tabulador, retorno y tabulador vertical (3) |
| Comparación de contenido en la idempotencia | 4 subpruebas (otro actor, otras versiones, otros cambios, otro motivo) |
| `ON CONFLICT DO NOTHING` | Idempotencia y reintento simultáneo con dos conexiones (2 errores) |
| Coherencia de compensación (servicio y disparador) | 1 falla y 4 errores |
| Compensación a lo sumo una vez (servicio e índice) | 3 |
| Ámbito desde un registro que existe | 2 |
| Versiones obligatorias en acciones de cambio | 1 error por acción de cambio y por caso |
| Tope total de `changes` | 1 |
| Cálculo de cambios dentro del bloque protegido | 3 |
| Bloqueo de `create`, `save` y `save_base` del ORM | 5 vías |
| `base_manager_name` | 2 vías |
| `CHECK` de forma, secretos y tamaño de `changes` | 6 subpruebas y la migración |
| Indicadores en los eventos de cuenta | 1 |
| Auditoría de folio, medición e identificador | 1 falla y 3 errores |
| `set_rollback` | 7 subpruebas |
| Criterio de campo sensible | Criterio, secretos y anidados |
| Paso de datos de la migración completo | Migración |

La prueba que fija el límite del `atomic()` interno no tiene control que quitar: documenta un comportamiento de Django.

### Evidencia que genera

Cada corrida escribe en `build/evidencia/` un Markdown y un JSON con fecha y hora de la Ciudad de México, commit, sistema, versiones, comando efectivo del servidor, perfil configurado y observado, `CONN_MAX_AGE`, base sintética, concurrencia de cada comprobación, esperado, observado, defectos y pendientes, más el registro del servidor. No contiene secretos. `build/` no se versiona: copia a `docs/evidencia/` el Markdown de las corridas que deban conservarse.

## Datos y secretos de ensayo fuera de producción

- **La app de ensayo no existe en la configuración normal.** `config.settings` no instala `ensayo` ni monta sus rutas. Solo `config.settings_ensayo` lo hace, y se niega a cargarse si no está `OVIAPI_ENSAYO=1` o si el nombre de la base no termina en `_ensayo`.
- **La autenticación de ensayo no es una sesión.** Identifica a una de tres cuentas sintéticas, sin contraseña utilizable, mediante el encabezado `X-Ensayo-Cuenta`. Solo existe con `settings_ensayo`.
- **Rutas reales de verificación en el ensayo.** API-006 configura autenticación JWT con consulta en línea; el ensayo de concurrencia conserva además `AutenticacionEnsayoVerificacion` para las cuentas sintéticas `qa-ensayo-vf-NN` (teléfono `+52 33 1200 NNNN` y correo `@example.invalid`, declarados y sin verificar), solo con `OVIAPI_ENSAYO_ACTIVO`. Esa clase actúa en las tres rutas de verificación y no autentica otras rutas. `accounts.test_sessions` cubre el flujo JWT, cookie y CSRF del producto; el ensayo usa la cuenta sintética por separado.
- **Entrega de códigos de ensayo.** `ensayo.entrega.EntregaEnsayo` guarda el código que generó el servicio real en la tabla `ensayo_codigoensayo` de la base de ensayo, dentro de la misma transacción del desafío, y el conductor lo lee por `/api/ensayo/verificacion/`. Se niega a funcionar (503 sin crear desafío) sin `OVIAPI_ENSAYO_ACTIVO`, sin la app `ensayo` instalada o con una base que no termine en `_ensayo`. En `accounts/` no hay código fijo ni atajo.
- **Proceso que atendió.** `ensayo.middleware.ProcesoEnsayoMiddleware` agrega `X-Ensayo-Pid` y `X-Ensayo-Hilo` a cada respuesta para medir el reparto también en las rutas del producto. Con otra configuración se niega a cargarse.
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
| Verificación de contactos con la sesión real del producto | API-006 y sus JWT/cookies/CSRF se comprueban en `accounts.test_sessions`; este ensayo usa su autenticador sintético y no reemplaza esas pruebas |
| Entrega por un proveedor real de SMS o correo | No hay proveedor. No se ensayan latencia, fallos ni reintentos del envío con los bloqueos tomados |
| A-01 completo: registro, verificación e invitación a un rancho | No existen inicio de sesión ni invitaciones |
| Límites por hora y por día agotados con el paso real del tiempo | Los 5 envíos por hora por cuenta y los 5/10 por destino exigen esperar 60 s entre envíos; el ensayo solo agota de golpe el registro por origen y los 5 desafíos por origen. Fronteras de las ventanas, vigencia de 10 minutos y valores exactos de `Retry-After` se prueban en `accounts/tests.py` con reloj controlado |
| Origen detrás de los proxies reales del despliegue | El ensayo fija `TRUSTED_PROXY_COUNT=1` y escribe `X-Forwarded-For` desde el conductor; la topología de proxies aún no existe (OPS) |
| Consulta de auditoría por `R/audit-events/` y `A/history/` (API-055) | Exigen sesión (API-006) y permisos por ámbito y por campo (API-009); no se implementaron |
| Rastro de permisos, resoluciones y anulaciones por HTTP (A-13, A-14, A-26) | No existen sus servicios ni rutas (otros issues). El rastro de cada acto se prueba en `core/test_audit.py` contra PostgreSQL con los modelos reales, no bajo el servidor |
| `TRUNCATE` de la auditoría con la cuenta de la aplicación | No hay disparador de `TRUNCATE` (lo usan `TransactionTestCase` y `manage.py flush`). Que la cuenta de base de datos del despliegue no sea dueña de la tabla ni tenga `TRUNCATE` es tarea de OPS |
| Mantenimiento excepcional y disociación de la auditoría (REGLAS 7.1) | No hay vía para saltarse los disparadores; requerirá un procedimiento propio con su rastro |
| Roles de base de datos separados (migración y ejecución) | El rol de ejecución no debe ser superusuario, ni dueño de `core_auditoria` ni de sus funciones, ni tener `TRUNCATE` sobre tablas que la referencien o que ella referencie. Tarea de OPS; el ensayo lo informa |
| Hecho y auditoría en bloques atómicos distintos | `set_rollback` solo alcanza el bloque en curso: si alguien aísla la auditoría en un `atomic()` interno y captura el error, el hecho se confirma sin rastro. Regla de uso fijada con una prueba, no garantía técnica |
| Carga, consulta y descarga contra un bucket S3 real (API-020) | No hay bucket ni credenciales. La escritura condicional, la huella de `head_object`, el versionado y la descarga con el enlace se comprobaron contra un almacén en memoria y contra el modelo de servicio de botocore, no contra AWS |
| RNF-05: envío de foto de 5 MB en ≤40 s | Requiere el bucket real y la conexión especificada; corresponde a OPS-010 |
| Vencimiento real de un enlace a los 300 s y enlace ya emitido tras retirar el permiso (API-020) | Requiere el bucket real; aquí se comprueba el parámetro firmado y que no se emiten enlaces nuevos |
| Limpieza de objetos huérfanos tras 24 horas (ADR-006) | No se implementó el proceso de mantenimiento |
| Foto pendiente por `sync/operations/` y canal restringido (A-12 sin conexión) | No existe esa ruta ni el «acuse propio» de `POST files/` |
| Lista de pendientes, recordatorio y escalación de la evidencia faltante (REGLAS 3.5) | No existen esas rutas ni las notificaciones |

## Defectos encontrados en otros componentes

El ensayo y su preparación destaparon estos puntos en código que no es de API-004. Salvo el punto 6, no se corrigieron aquí; se registran para sus responsables.

1. **Un parto rechazado no deja acuse durable** (API-002, `core/services.py`, `create_birth_atomic`). El registro de la operación se crea dentro de la misma transacción que el parto, así que un rechazo de negocio lo revierte también. ADR-005 pide conservar el resultado conocido, incluido el rechazo.
2. **Una edición versionada no actualiza `updated_at` ni `updated_by`** (API-003, `core/versioning.py`, `update_versioned`): guarda solo los campos cambiados y `version`. Desde API-055, cuando recibe contexto de auditoría sí los actualiza; sin contexto sigue igual.
3. **Código de error fuera del catálogo** (API-002, `core/services.py`): usaba `IDENTIFIER_CONFLICT`, que no está en `core/exceptions.py` (corregido en `testing` con el PR #68: ahora `ALREADY_EXISTS`); además los errores de dominio del parto no tienen traducción a HTTP en `core`.
4. **El contenedor no arranca con el perfil del SRS** (OPS-002): el `Dockerfile` lanza Gunicorn con `--workers 2` y la clase `sync` por omisión, sin `--worker-class gthread` ni `--threads 2`, y `compose.yaml` lo sustituye por `runserver`.
5. **`settings.py` no define tiempo límite de conexión a la base**: con el puerto cerrado, la conexión esperó más de 60 segundos en Windows. `tools/verificar.py` usa un límite propio para su sonda.
6. **El anidamiento excesivo de JSON dependía de la versión de Python** (API-005, `accounts/parsers.py`, `SafeJSONParser`). Solo se rechazaba cuando la biblioteca `json` lanzaba `RecursionError`: Python 3.13 lo hace con 5000 niveles, pero Python 3.12, el del proyecto, los interpreta, y un cuerpo así recibía `400 VALIDATION_ERROR` en lugar del `400 INVALID_REQUEST` documentado (4 fallas en Docker; en Windows con 3.13 pasaba). **Corregido** en esta tarea con un límite explícito de 32 niveles (`MAX_JSON_DEPTH`) y la prueba `HardeningTests.test_nesting_limit_does_not_depend_on_python_version`, que falla sin el límite también en 3.13.

Puntos encontrados durante API-055 en código que no es de esa tarea. No se corrigieron; se registran para sus responsables:

7. **`created_by_type` queda en `SYSTEM` con un autor humano** (API-002, `core/services.py`, `create_folio_for_stay`, `create_measurement` y `create_identifier`, líneas 492, 510 y 549): fijan `created_by` pero no `created_by_type`, cuyo valor por omisión en `BaseRegistro` es `SYSTEM`. Lo mismo hace la base sintética del ensayo con ranchos y estancias. Solo la tabla de auditoría tiene una restricción de coherencia (ver README, «API-055»). **Corregido en `testing` con el PR #68** para los tres servicios; la base sintética del ensayo sigue igual.
8. **Regla de sistema en filas de usuario** (API-002, `core/services.py`, `create_birth_atomic`, líneas 334–445): guarda `created_by_rule="create_birth_atomic"` en filas con `created_by_type="USER"`. DOC-003 §1.7 reserva la regla para el actor de sistema. En la auditoría ya no ocurre.
9. **Fecha efectiva del parto sin tipar** (API-002, `core/services.py`, `create_birth_atomic`): tras validar la fecha, `effective_date` se reasigna con el texto original del cuerpo. La hora (`effective_time`) también llegaba sin validar; **corregido en `testing` con el PR #68**, que la valida como hora con zona y la combina con la fecha. Desde entonces la auditoría del parto copia ese mismo instante (revisión del PR #71).
10. **Motivo de revocación y de folio más cortos que el contrato** (API-002, `core/models.py`, líneas 114 y 252): `Vinculo.revocation_reason` y `FolioEstancia.motivo` admiten 500 caracteres; el tipo Motivo de CONTRATOS_API §1.6.2 admite hasta 1,000. **Corregido en `testing` con el PR #68** (1,000 caracteres, editando `core/0001`).
11. **Borrado en cascada de las crías de un parto** (API-002, `core/models.py`, línea 400): `CriaParto.birth` usa `CASCADE`. Ninguna ruta borra partos, pero REGLAS 7.1 descarta borrar hechos guardados; `PROTECT` sería coherente con el resto del esquema. **Corregido en `testing` con el PR #68** (`PROTECT`).

## Registro de evidencia

| Fecha (Ciudad de México) | Base del código | Equipo | Comando | Resultado |
|---|---|---|---|---|
| 2026-11-20 23:53 | `f71117e` más los cambios de API-004 aún sin commit | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | Código 0. Configuración y despliegue: pasan, con las 4 advertencias conocidas. Migraciones: sin generar, desde cero y revertidas a cero. Pruebas: 95 ejecutadas, 0 omitidas. Ensayo en modo `hilos`: 11 pasan, 2 no ejecutadas en este modo, 9 pendientes; el canario de variable global mostró su defecto (22 mezclas en 48 peticiones). [Evidencia](evidencia/ensayo_concurrencia_hilos_20261120-235306.md) |
| 2026-11-21 00:42 | La misma, desde una copia limpia de los archivos que irían al commit (sin `.env` ni metadatos de git, por eso la evidencia dice commit `None`) | Docker Desktop sobre WSL 2: `python:3.12-slim` (Python 3.12.16) y `postgres:17` (17.12) | `python tools/verificar.py --concurrencia gthread`, con las variables del flujo de CI | Código 0. Configuración, despliegue y migraciones: pasan. Pruebas: 92 ejecutadas, 3 omitidas (las que consultan git). Ensayo en modo `gthread` con Gunicorn 27.0.1: 13 pasan, 9 pendientes; reparto observado 2 procesos × 2 hilos; máximo 4 conexiones durante la carga y 1 después; los dos canarios mostraron su defecto (20 mezclas en 48 peticiones; una clave duplicada desde procesos distintos). [Evidencia](evidencia/ensayo_concurrencia_gthread_20261121-004217.md) |
| 2026-11-21 00:55 | La misma, montando el repositorio directamente | Igual | Los comandos de «Repetir la corrida de CI en Docker» | Código 0, con el mismo resultado |
| 2026-11-21 00:48 | La misma copia limpia | Imagen construida con el `Dockerfile` y el `.dockerignore` | `docker build` y revisión del contenido | La imagen no contiene `ensayo/`, `tools/`, `config/settings_ensayo.py`, `load_d4_parto.py`, archivos de prueba, `.env`, `build/` ni `.github/`. Corre como usuario `app`. `manage.py check` carga la configuración de producción; `manage.py test` encuentra 0 pruebas; `import ensayo` falla; sin clave y con `DJANGO_DEBUG=false` se niega a arrancar |
| 2026-11-21 01:43 | `1e2a079` más API-005 y su incorporación al ensayo, sin commit; copia limpia sin `.env` | Docker Desktop sobre WSL 2: `python:3.12-slim` (Python 3.12.16) y `postgres:17` (17.12) | `python tools/verificar.py --concurrencia gthread`, con las variables del flujo de CI | **Código 1.** Pasos 1–4b pasan; pruebas: 188 ejecutadas, 3 omitidas, 4 fallas, todas subpruebas de `accounts.tests.HardeningTests.test_deeply_nested_json_is_invalid_request` (`VALIDATION_ERROR` en lugar de `INVALID_REQUEST`): Python 3.12 interpreta 5000 niveles de JSON sin `RecursionError` y 3.13 no. El ensayo se omitió. Se corrigió en `accounts/parsers.py` (límite explícito de 32 niveles) con una prueba nueva |
| 2026-11-21 01:45 | La misma, montando el repositorio con `PYTHON_DOTENV_DISABLED=1` | Igual | Los comandos de «Repetir la corrida de CI en Docker» | **Código 1**, con las mismas 4 fallas |
| 2026-11-21 01:48 | `1e2a079` más API-005, su incorporación al ensayo y la corrección de `accounts/parsers.py`, sin commit; copia limpia sin `.env` (la evidencia dice commit `None`) | Docker Desktop sobre WSL 2: `python:3.12-slim` (Python 3.12.16) y `postgres:17` (17.12) | `python tools/verificar.py --concurrencia gthread`, con las variables del flujo de CI | Código 0. Configuración y despliegue: pasan, con las 4 advertencias conocidas. Migraciones: sin generar, desde cero y revertidas a cero. Pruebas: 189 ejecutadas, 3 omitidas (las que consultan git). Ensayo en modo `gthread` con Gunicorn 27.0.1: 24 pasan, 14 pendientes; reparto 2 procesos × 2 hilos y las 9 ráfagas de `auth/` atendidas por los 2 procesos; máximo 4 conexiones durante la carga y 1 después; canarios: 11 mezclas en 48 peticiones y una clave duplicada desde procesos distintos. API-005: registro por origen 5×201 y 7×429; IPv6 /64 5×201 y 7×429 y la otra /64 201; mismo contacto 8×201; intervalo 1×202 y 7×429; destino 1×202 y 7×429; origen 5×202 y 3×429; confirmación 1×200 y 9×400, versión 1 → 2; tope 12×400 y el correcto 400, 5 intentos, `LOCKED`; reciclado 2×200 y 6×400, una cuenta verificada; 93 respuestas de `auth/` sin 5xx. [Evidencia](evidencia/ensayo_concurrencia_gthread_20261121-014902.md) |
| 2026-11-21 01:51 | La misma, montando el repositorio (con el `.env` del equipo presente) y `PYTHON_DOTENV_DISABLED=1` | Igual | Los comandos de «Repetir la corrida de CI en Docker» | Código 0, con los mismos números salvo el canario de variable global (16 mezclas en 48 peticiones) |
| 2026-11-21 01:55 | La misma, en el árbol de trabajo | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | Código 0. Configuración y despliegue: pasan, con las 4 advertencias conocidas. Migraciones: sin generar, desde cero y revertidas a cero. Pruebas: 192 ejecutadas, 0 omitidas. Ensayo en modo `hilos`: 21 pasan, 3 no ejecutadas en este modo (reparto, canario de candado y reparto de `auth/`), 14 pendientes; canario de variable global: 26 mezclas en 48 peticiones; las 9 comprobaciones de API-005 con los mismos conteos que en `gthread`, en un solo proceso. [Evidencia](evidencia/ensayo_concurrencia_hilos_20261121-015510.md) |
| 2026-11-21 01:41 | `1e2a079` más API-005 y su incorporación al ensayo, antes de la corrección de `accounts/parsers.py` | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | Código 0; pruebas: 191 ejecutadas, 0 omitidas; ensayo: 21 pasan, 3 no ejecutadas en este modo, 14 pendientes. En Python 3.13 la falla de anidamiento no aparece |
| 2026-11-21 01:30–01:36 | Copias del árbol con controles de `accounts/services.py` quitados a propósito (el repositorio no se tocó) | Docker, igual que arriba | `python tools/ensayo_concurrencia.py --servidor gthread` | Ver la tabla de «Cómo se sabe que el ensayo detecta fallos»: código 1, código 1 y código 0 (este último, sin detección) |
| 2026-11-21 03:37 | `5a870dc` más API-055 sin commit, en el árbol de trabajo | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | Código 0. Configuración y despliegue: pasan, con las 4 advertencias conocidas. Migraciones: sin generar, desde cero (con `core.0003_auditoria_inmutable`) y revertidas a cero. Pruebas: 243 ejecutadas, 0 omitidas. Ensayo en modo `hilos`: 24 pasan, 3 no ejecutadas en este modo, 17 pendientes; canario de variable global: 24 mezclas en 48 peticiones. API-055: 1 evento `BIRTH_CREATED` tras 41 envíos del parto; 6/6 intentos de modificar o borrar rechazados y fila intacta; 1 evento `UPDATE` 1 → 2 tras 8 ediciones simultáneas (1×200, 7×409). [Evidencia](evidencia/ensayo_concurrencia_hilos_20261121-033618.md) |
| 2026-11-21 03:41 | La misma, desde una copia limpia sin `.env` ni metadatos de git (la evidencia dice commit `None`) | Docker Desktop sobre WSL 2: `python:3.12-slim` (Python 3.12.16) y `postgres:17` | `python tools/verificar.py --concurrencia gthread`, con las variables del flujo de CI | Código 0. Pasos 1–4b pasan. Pruebas: 240 ejecutadas, 3 omitidas (las que consultan git). Ensayo en modo `gthread`: 27 pasan, 17 pendientes; reparto 2 procesos × 2 hilos y las 9 ráfagas de `auth/` en los 2 procesos; máximo 4 conexiones durante la carga y 1 después; canarios: 14 mezclas en 48 peticiones y una clave duplicada desde procesos distintos. API-055: las 3 comprobaciones pasan con los mismos números que en `hilos` |
| 2026-11-21 03:43 | La misma copia, segunda corrida seguida | Igual | Igual | Código 0, con los mismos números salvo el canario de variable global (16 mezclas en 48 peticiones) y la cuenta ganadora de la edición simultánea. [Evidencia](evidencia/ensayo_concurrencia_gthread_20261121-034345.md) |
| 2026-11-21 03:20–03:55 | Copias del árbol con controles de API-055 quitados a propósito (el repositorio no se tocó) | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `manage.py test core.test_audit` (y `ensayo`) y `tools/ensayo_concurrencia.py --servidor hilos` | Ver la tabla de API-055 en «Cómo se sabe que el ensayo detecta fallos»: código 1 en los 16 casos y en el ensayo |
| 2026-11-21 04:31 | `5a870dc` más API-055 con las correcciones de la revisión independiente, sin commit, en el árbol de trabajo | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | Código 0. Configuración y despliegue: pasan, con las 4 advertencias conocidas. Migraciones: sin generar, desde cero y revertidas a cero. Pruebas: 256 ejecutadas, 0 omitidas. Ensayo en modo `hilos`: 24 pasan, 3 no ejecutadas en este modo, 17 pendientes y 1 informativa (la cuenta es superusuario, dueña de la tabla y de las funciones, y tiene `TRUNCATE`); canario de variable global: 23 mezclas en 48 peticiones. API-055: 1 evento `BIRTH_CREATED`; 6/6 intentos de modificar o borrar rechazados y fila intacta; 1 evento `UPDATE` 1 → 2. [Evidencia](evidencia/ensayo_concurrencia_hilos_20261121-043139.md) |
| 2026-11-21 04:31 | La misma, desde una copia limpia sin `.env` ni metadatos de git (la evidencia dice commit `None`) | Docker Desktop sobre WSL 2: `python:3.12-slim` (Python 3.12.16) y `postgres:17` | `python tools/verificar.py --concurrencia gthread`, con las variables del flujo de CI | Código 0. Pasos 1–4b pasan. Pruebas: 253 ejecutadas, 3 omitidas (las que consultan git). Ensayo en modo `gthread`: 27 pasan, 17 pendientes, 1 informativa (mismos privilegios); reparto 2 procesos × 2 hilos; máximo 4 conexiones durante la carga y 1 después; canarios: 20 mezclas en 48 peticiones y una clave duplicada desde procesos distintos. API-055: las 3 comprobaciones pasan |
| 2026-11-21 04:33 | La misma copia, segunda corrida seguida | Igual | Igual | Código 0, con los mismos números salvo el canario de variable global (15 mezclas en 48 peticiones). [Evidencia](evidencia/ensayo_concurrencia_gthread_20261121-043331.md) |
| 2026-11-21 04:05–04:20 | Copias del árbol con los controles nuevos de la revisión quitados a propósito (el repositorio no se tocó) | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `manage.py test core.test_audit` | Código 1 en los 22 casos; ver la segunda tabla de API-055 en «Cómo se sabe que el ensayo detecta fallos» |
| 2026-11-21 | `266d947` (PR #69, API-004), `5a870dc` (PR #70, API-005) y `dff9509` (PR #71, API-055) | Ubuntu, Python 3.12 (GitHub Actions) | `python tools/verificar.py --concurrencia gthread`, flujo `Verificaciones` | Las tres corridas terminaron bien (1 min 2 s, 2 min 36 s y 2 min 39 s). Solo se vio el resultado en la lista de corridas; no se revisó el artefacto de evidencia |
| 2026-11-23 01:24 | `211ecc7` (merge de `testing` en la rama de API-005) más la corrección de la revisión del PR #70, sin commit | Windows 11, Python 3.13.7, PostgreSQL 17.12; y Docker con Python 3.12.16 y `postgres:17` | `python tools/verificar.py --concurrencia hilos` y `--concurrencia gthread` | **Código 1 en los dos.** Pruebas: pasan. Ensayo: las 5 comprobaciones que registran partos recibieron `400 VALIDATION_ERROR`. Causa: `testing` trae desde el PR #68 la validación de `effective_time` como hora con zona (`HH:MM:SSZ`) y el ensayo de API-004 enviaba fecha y hora completas. Las dos piezas se integraron por separado, así que el ensayo falla en `testing` y en todo PR que parta de ahí |
| 2026-11-23 01:27 | La misma, con `tools/ensayo_concurrencia.py` enviando `18:00:00Z`; copia limpia sin `.env` (la evidencia dice commit `None`) | Docker Desktop sobre WSL 2: `python:3.12-slim` (Python 3.12.16) y `postgres:17` | `python tools/verificar.py --concurrencia gthread`, con las variables del flujo de CI | Código 0. Migraciones: sin generar, desde cero y revertidas a cero (incluye `accounts/0006`). Pruebas: 205 ejecutadas, 3 omitidas (las que consultan git). Ensayo: 24 pasan, 14 pendientes; 2 procesos × 2 hilos y las 9 ráfagas de `auth/` atendidas por los 2 procesos. Mismo teléfono en disputa: 1×200, 1×409 `STATE_CONFLICT` y 6×400; solo la cuenta de la 200 quedó verificada. 93 respuestas de `auth/` sin 5xx. [Evidencia](evidencia/ensayo_concurrencia_gthread_20261123-012755.md) |
| 2026-11-23 01:28 | La misma, en el árbol de trabajo | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | Código 0. Pruebas: 208 ejecutadas, 0 omitidas. Ensayo: 21 pasan, 3 no ejecutadas en este modo, 14 pendientes. Mismo teléfono en disputa: 1×200, 1×409 y 6×400. [Evidencia](evidencia/ensayo_concurrencia_hilos_20261123-012846.md) |
| 2026-11-23 01:35 | Copia de la anterior con el bloqueo consultivo del destino quitado de `_confirm` (el repositorio no se tocó) | Docker, igual que arriba | `python tools/ensayo_concurrencia.py --servidor gthread` | Código 1: ver la tabla de «Cómo se sabe que el ensayo detecta fallos» |
| 2026-11-23 01:43 | Merge de la rama de API-005 corregida (`0665563`, que ya trae `testing`) en la de API-055, más el ajuste de la revisión del PR #71 (hora efectiva del parto en la bitácora), sin commit; copia limpia sin `.env` (la evidencia dice commit `None`) | Docker Desktop sobre WSL 2: `python:3.12-slim` (Python 3.12.16) y `postgres:17` | `python tools/verificar.py --concurrencia gthread`, con las variables del flujo de CI | Código 0. Migraciones: sin generar, desde cero y revertidas a cero. Pruebas: 272 ejecutadas, 3 omitidas (las que consultan git). Ensayo: 27 pasan, 17 pendientes, 1 informativa; 2 procesos × 2 hilos. Auditoría del parto reenviado: 1 evento `BIRTH_CREATED` con hora efectiva `2026-11-10T18:00:00Z`, la misma que el parto en la base. Mismo teléfono en disputa: 1×200, 1×409 y 6×400. [Evidencia](evidencia/ensayo_concurrencia_gthread_20261123-014301.md) |
| 2026-11-23 01:43 | La misma, en el árbol de trabajo | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | Código 0. Pruebas: 275 ejecutadas, 0 omitidas. Ensayo: 24 pasan, 3 no ejecutadas en este modo, 17 pendientes, 1 informativa. [Evidencia](evidencia/ensayo_concurrencia_hilos_20261123-014356.md) |
| 2026-11-23 01:50 | La misma, quitando a propósito `hora_efectiva=birth.effective_time` de `create_birth_atomic` (se restauró enseguida) | Windows 11, igual | `manage.py test core.test_audit.PartoYAltasAuditadasTests` | Código 1: falla `test_hora_efectiva_conocida_es_el_mismo_instante_en_el_parto_y_en_la_bitacora`; las otras 5 pasan |
| 2026-11-30 17:25 | `9ec722f` (API-020), quitando un control a la vez en el árbol de trabajo (cada archivo se restauró enseguida) | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `manage.py test apps.storage` | Código 1 en los 30 casos; ver la tabla de API-020 en «Cómo se sabe que estas pruebas detectan fallos» |
| 2026-11-30 17:44 | `aba6200` (API-020), árbol limpio | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | **Código 1.** Pruebas: 651 ejecutadas, 1 falla: `ensayo.tests.ConductorTests.test_el_entorno_del_ensayo_no_depende_del_env_de_desarrollo`, porque el conductor del ensayo no fijaba las variables `EVIDENCE_*` nuevas de `settings.py`. Además falló el paso 2, pero por la forma de lanzar la corrida y no por el código: las variables de desarrollo (`PRIVACY_NOTICE_VERSION=dev-…`) iban en el entorno del proceso en vez de en un `.env`. El ensayo se omitió |
| 2026-11-30 18:00 | `c56c211` (API-020, con las variables `EVIDENCE_*` fijadas en el conductor del ensayo), árbol limpio, sin `.env` y con el entorno mínimo del flujo de CI (`DB_*`, clave de Django y `DJANGO_DEBUG=false`) | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | Código 0. Configuración y despliegue: pasan, con las 4 advertencias conocidas. Migraciones: sin generar, desde cero (con `core.0013_evidencias_privadas`) y revertidas a cero. Pruebas: 651 ejecutadas, 0 omitidas (52 de `apps.storage`). Ensayo en modo `hilos`: 24 pasan, 3 no ejecutadas en este modo, 17 pendientes, 1 informativa. [Evidencia](evidencia/ensayo_concurrencia_hilos_20261130-181351.md) |
| 2026-12-01 21:42 | `73dabf3` (`origin/testing` sin cambios, línea base de API-038), árbol limpio, sin `.env` y con el entorno mínimo del flujo de CI | Windows 11, Python 3.13.7, PostgreSQL 17.12 | `python tools/verificar.py --concurrencia hilos` | **Código 1.** Pasos 1–4b pasan (4 advertencias conocidas de despliegue). Pruebas: 1077 ejecutadas, 0 omitidas, 4 fallas y 1 error que no son de API-038: `apps.storage.test_evidencias.ContenidoYLimitesTests.test_peticion_estricta` (falla y error), `apps.synchronization.test_api.OfflineSyncApiTests.test_online_birth_and_legacy_birth_recover_same_receipt_through_sync`, `...OfflineSyncApiTests.test_online_result_is_recovered_through_sync_without_duplicate_fact` y `apps.synchronization.test_dispatch.ReliableCrossRouteConcurrencyTests.test_simultaneous_online_and_sync_delivery_has_one_durable_outcome`. El ensayo se omitió |
| 2026-12-01 22:12 | `d9dad12` (API-038 sobre `73dabf3`), árbol limpio, igual | Windows 11, igual | `python tools/verificar.py --concurrencia hilos` | **Código 1.** Pasos 1–4b pasan (`core.0027_weaning_reference_config` aplica y revierte). Pruebas: 1102 ejecutadas (las 25 nuevas pasan), 0 omitidas, exactamente las mismas 4 fallas y 1 error de la línea base. El ensayo se omitió |
| 2026-12-01 22:13 | `d9dad12`, igual | Windows 11, igual | `python tools/ensayo_concurrencia.py --servidor hilos` | Código 0. 30 pasan, 3 no ejecutadas en este modo, 19 pendientes, 1 informativa. No acredita Gunicorn `gthread` (no se corrió: Docker Desktop cerrado). [Evidencia](evidencia/ensayo_concurrencia_hilos_20261201-221316.md) |

Al agregar una fila, anota el commit exacto y si el árbol tenía cambios sin commit; la evidencia del ensayo ya lo incluye.

## Límites de lo comprobado

- **El flujo de GitHub Actions no se ha ejecutado con los cambios del 2026-11-23** (sí pasó con los commits anteriores de los PR #69, #70 y #71). El modo `gthread` sí corrió en Docker con Python 3.12 (dos veces seguidas con código 0 tras la corrección de `accounts/parsers.py`, una de ellas sin `.env`), pero en un contenedor Debian sobre WSL 2, no en el runner de Ubuntu de GitHub.
- El ensayo se ejecutó contra Gunicorn lanzado por el propio script, no contra el contenedor de despliegue: el `Dockerfile` todavía no arranca con `gthread` (ver «Defectos encontrados», punto 4).
- El modo `hilos` usa un servidor distinto del de despliegue: sirve para validar el ensayo, no el servidor.
- En Windows las pruebas corrieron con Python 3.13.7; el proyecto declara 3.12, que es el que usan Docker y CI.
- De `core`, el ensayo ejercita servicios reales a través de rutas de ensayo, no las rutas del producto, que aún no existen. Cuando existan, cada módulo debe incorporar sus propios ensayos de A-03, A-06 y A-24. API-005 ya se ensaya por sus rutas reales, pero con autenticación y entrega de ensayo.
- La detección de las comprobaciones de API-005 se demostró rompiendo controles a mano (tabla en «Cómo se sabe que el ensayo detecta fallos»), no con un canario permanente. Quitar solo el `select_for_update` del desafío no se detecta, porque otros dos bloqueos lo cubren.
- La imagen Docker se construyó y se revisó a mano una vez; la prueba automática de `.dockerignore` interpreta sus reglas, no construye la imagen.
- No mide capacidad: memoria, CPU y latencias bajo carga corresponden a OPS-010.
- API-055: la inmutabilidad se comprobó con la cuenta de base de datos de desarrollo y de CI, que es dueña de las tablas; con ella `TRUNCATE` y desactivar disparadores siguen siendo posibles. El rastro de permisos, resoluciones y anulaciones se probó con los modelos y el servicio, no por rutas del producto, que no existen.
- API-020: las evidencias se probaron con `AlmacenMemoria` y con el modelo de servicio de botocore; **nunca contra un bucket**. Los envíos simultáneos se probaron con hilos y conexiones reales de PostgreSQL en `TransactionTestCase`, no bajo Gunicorn ni dentro de `tools/ensayo_concurrencia.py`. La migración `core.0013` se aplicó y se revirtió sobre una base vacía (pasos 4 y 4b); su paso de datos no se probó con filas previas porque ningún servicio anterior las creaba.


## Integración local de los PR84–100, 1 de diciembre de 2026

Revisión por rama y correcciones reunidas en `integration/api-17-prs-20261201`; véase [informe](REVISION_17_PRS.md). Se comprobaron carga/configuración, sintaxis, grafo y estado de migraciones sin aplicarlas, y ascendencia de los17 PR. No se ejecutó la suite integrada, los ensayos de concurrencia ni migraciones en PostgreSQL. Los resultados anteriores son históricos de sus respectivas revisiones.
