#!/usr/bin/env bash
set -eu
umask 077
cd /opt/oviapp

dc() {
  sudo docker compose -p oviapp-demo -f compose.aws.yaml -f compose.caddy.yaml -f compose.static.yaml "$@"
}

(cd "$HOME" && sha256sum -c oviapp-api-workspace.sha256)
dc config --quiet
dc ps api db caddy
api_id=$(dc ps -q api)
if [ -z "$api_id" ]; then
  printf '%s\n' 'El proyecto oviapp-demo no tiene un contenedor api en ejecución.' >&2
  exit 1
fi
api_image=$(sudo docker inspect -f '{{.Config.Image}}' "$api_id")
db_name=$(dc exec -T api python manage.py shell -v 0 -c 'from django.db import connection; c=connection.cursor(); c.execute("SELECT current_database()"); print(c.fetchone()[0])')
test -n "$db_name"
printf 'Base que usa la API: %s\n' "$db_name"
read -r -p 'Confirma el nombre exacto de la base de demo: ' confirm_db
test "$confirm_db" = "$db_name"

stamp=$(date -u +%Y%m%d%H%M%S)
mkdir -p "$HOME/oviapp-backups" /opt/oviapp/release
backup="$HOME/oviapp-backups/${db_name}-antes-${stamp}.dump"
dc exec -T db sh -ec 'exec pg_dump -U "$POSTGRES_USER" -d "$1" -Fc' sh "$db_name" > "$backup"
test -s "$backup"
dc exec -T db pg_restore --list < "$backup" > /dev/null
printf 'Respaldo local: %s\n' "$backup"

release=$(mktemp -d /opt/oviapp/release/api.XXXXXX)
tar -xzf "$HOME/oviapp-api-workspace.tar.gz" -C "$release"
for entry in Dockerfile.aws config/settings_aws.py; do
  if [ ! -f "$release/$entry" ]; then cp "api/$entry" "$release/$entry"; fi
done
test -f "$release/apps/core/management/commands/seed_portal_demo.py"

sudo docker tag "$(sudo docker inspect -f '{{.Image}}' "$api_id")" "oviapi:antes-${stamp}"
sudo docker build -f "$release/Dockerfile.aws" -t "$api_image" "$release"
dc run --rm --no-deps --pull never api python manage.py migrate --noinput
dc run --rm --no-deps --pull never api python manage.py collectstatic --noinput
dc up -d --no-deps --no-build --pull never --force-recreate api
dc ps api
curl -fsS --retry 5 --retry-delay 2 https://oviapi.duckdns.org/api/health/
