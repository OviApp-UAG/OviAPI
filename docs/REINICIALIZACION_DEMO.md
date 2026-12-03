# Reinicializar la base exclusiva de demostración

`seed_demo` es un comando de Django. Su carga usa la conexión configurada de
OviAPI y se cancela ante una base con datos de negocio. La eliminación es una
operación aparte, reservada al operador de PostgreSQL.

## Identificar el destino sin mostrar secretos

Desde la sesión autorizada del servidor, identifica los contenedores reales
de API y PostgreSQL y asígnalos a `API_CONTAINER` y `PG_CONTAINER`.

```bash
sudo docker ps --format '{{.Names}}  {{.Image}}'
sudo docker exec "$API_CONTAINER" python -c 'import os; os.environ.setdefault("DJANGO_SETTINGS_MODULE","config.settings"); from django.conf import settings; db=settings.DATABASES["default"]; print({k:db[k] for k in ("HOST","PORT","NAME","USER")})'
```

Asigna el nombre confirmado a `DEMO_DB`, el propietario a `DB_OWNER` y el
usuario autorizado para respaldar y crear bases a `PG_ADMIN`. Comprueba que
la API realmente usa esa conexión, que los datos son de demostración y que
ningún otro servicio depende de ellos. Confirma la versión de la imagen y sus
migraciones, además de la codificación, configuración regional y privilegios
de la base. Ante nombres reservados como `postgres`, `template0` o
`template1`, o cualquier duda sobre el destino, detén la operación.

## Respaldo y restauración de ensayo

Usa un directorio privado fuera del repositorio y del volumen de PostgreSQL.
Conserva también las referencias a versiones de evidencias en S3. Antes del
respaldo definitivo, detén o bloquea las escrituras por el mecanismo de
mantenimiento del despliegue.

```bash
umask 077
sudo docker exec "$PG_CONTAINER" pg_dump -U "$PG_ADMIN" --create -Fc \
  --dbname="$DEMO_DB" > "$BACKUP" &&
  test -s "$BACKUP" &&
  sha256sum "$BACKUP"
```

Comprueba los códigos de salida. Restaura este archivo en una base nueva
desechable usando `pg_restore --exit-on-error`, sin `--create` en el ensayo
para que se restaure al destino de prueba. Verifica contenido, migraciones,
conteos y accesos esperados. Haz la primera prueba completa del seed en otra
base desechable, con la misma revisión de OviAPI y sin reutilizar la publicada.

## Borrado y carga definitiva

Cuando el respaldo se haya restaurado correctamente y el ensayo de la seed
haya pasado, conserva detenido el servicio que escribe. Ante conexiones
persistentes, identifica sus clientes y verifica el alcance. `dropdb` se
ejecuta sin `--force` para que falle si la base sigue en uso.

```bash
sudo docker exec "$PG_CONTAINER" dropdb --maintenance-db=postgres \
  -U "$PG_ADMIN" -- "$DEMO_DB"
```

Recrea solamente `$DEMO_DB` con el propietario, privilegios y configuración
regional identificados antes del borrado. Aplica las migraciones de la
versión desplegada. Ejecuta [el comando de seed](../README.md#seed-integral-de-demostración)
contra ese nombre exacto. Valida el contenido, restablece la API y prueba el
acceso por HTTPS desde los clientes.

Si falla el restablecimiento, conserva detenido el servicio, revisa la base
parcial y restaura el archivo validado con `pg_restore --exit-on-error
--create --dbname=postgres`. Ejecuta esa restauración solo después de retirar
la base parcial identificada y comprobar que el archivo original corresponde
a ese nombre. Conserva el volumen de Docker, los usuarios de PostgreSQL y
los objetos en S3.
