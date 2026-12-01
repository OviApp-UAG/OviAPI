#!/usr/bin/env bash
set -eu
cd /opt/oviapp

if [ "$#" -ne 1 ]; then
  printf '%s\n' 'Uso: bash seed-demo-aws.sh correo@ejemplo.com' >&2
  exit 1
fi

dc() {
  sudo docker compose -p oviapp-demo -f compose.aws.yaml -f compose.caddy.yaml -f compose.static.yaml "$@"
}

db_name=$(dc exec -T api python manage.py shell -v 0 -c 'from django.db import connection; c=connection.cursor(); c.execute("SELECT current_database()"); print(c.fetchone()[0])')
test -n "$db_name"
printf 'Base que usa la API: %s\n' "$db_name"
read -r -p 'Confirma el nombre exacto de la base de demo: ' confirm_db
test "$confirm_db" = "$db_name"
dc exec -T api python manage.py seed_portal_demo --email "$1" --database-name "$db_name" --confirm-demo
