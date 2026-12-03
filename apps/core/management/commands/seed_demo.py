"""Datos sintéticos reproducibles para una base vacía dedicada a OviApp."""
import json
import os
import secrets
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from random import Random
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from apps.accounts.access_policy import PROFILE_CATALOG, PermissionCode
from apps.accounts.contacts import normalize_email, normalize_phone
from apps.animals.domain_models import AnimalCatalogValue
from apps.associations.models import Association
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import metadata


RULE = 'seed_demo_integral'
ZONE = ZoneInfo('America/Mexico_City')
RANCHES = (
    ('El Encino', 'Tepatitlán de Morelos', 'Loma de los Encinos', 0),
    ('Los Mezquites', 'Acatic', 'Mesa del Mezquite', 1),
    ('Santa Elena', 'Zapotlanejo', 'Cañada del Arroyo', 1),
    ('La Esperanza', 'Tototlán', 'Valle del Guayabo', 2),
    ('El Roble', 'Arandas', 'Cruce del Robledal', 0),
    ('Las Palmas', 'Jalostotitlán', 'Barranca de las Palmas', 2),
    ('San Miguel', 'San Miguel el Alto', 'Cerrito del Carrizal', 2),
)
# Los números 202-555-0100 a 0199 están reservados para usos ficticios.
ACCOUNTS = (
    ('Mariana Salcedo Paredes', 'mariana.salcedo', 'Administración de Altos del Encino'),
    ('Diego Navarro Cárdenas', 'diego.navarro', 'Evaluación técnica de Altos del Encino'),
    ('Gabriela Orozco Ibarra', 'gabriela.orozco', 'Administración de Valles del Mezquite'),
    ('Lucía Gómez del Río', 'lucia.gomez', 'Propiedad de Los Mezquites y Santa Elena'),
    ('Mateo Ríos Villaseñor', 'mateo.rios', 'Propiedad de La Esperanza, Las Palmas y San Miguel'),
    ('Rosa Hernández Vázquez', 'rosa.hernandez', 'Trabajo de campo con permisos recortados'),
    ('Andrés Flores Cueva', 'andres.flores', 'Vínculo veterinario sin acreditación profesional'),
)


@dataclass
class Context:
    today: date
    anchor: datetime
    rng: Random
    attach_evidence: bool = False
    evidence_journal: Path | None = None
    stats: Counter = field(default_factory=Counter)
    ranches: list = field(default_factory=list)
    owners: list = field(default_factory=list)
    associations: list = field(default_factory=list)
    admins: list = field(default_factory=list)
    evaluator: object = None
    worker: object = None
    veterinarian: object = None


def domain_models():
    return [
        model for model in apps.get_models()
        if model.__module__.startswith('apps.') and model._meta.managed and not model._meta.proxy
    ]


def new_account(user_model, *, name, email, phone, password, started):
    account = user_model(
        nombre=name, email=email, phone=phone, date_joined=started,
        email_verified=True, email_verified_at=started,
        phone_verified=True, phone_verified_at=started,
        privacy_notice_version=settings.PRIVACY_NOTICE_VERSION,
        privacy_accepted_at=started if settings.PRIVACY_NOTICE_VERSION else None,
    )
    validate_password(password, user=account)
    account.set_password(password)
    account.save()
    return account


def link(user, profile, started, *, ranch=None, association=None, permissions=None, principal=False):
    granted = PROFILE_CATALOG['1.1'][profile].max_permissions
    if permissions is not None:
        if not permissions <= granted:
            raise CommandError(f'El fixture excede los permisos del perfil {profile}.')
        granted = permissions
    return Vinculo.objects.create(
        user=user, scope_type='RANCH' if ranch else 'ASSOCIATION', ranch=ranch,
        association=association, profile=profile, profile_version='1.1',
        permissions=sorted(permission.value for permission in granted),
        valid_from=started, principal=principal,
        **metadata(ranch.official_owner if ranch else user),
    )


def seed_memberships(ctx, primary_email, primary_phone, primary_password):
    user_model = get_user_model()
    started = ctx.anchor - timedelta(days=730)
    principal = new_account(
        user_model, name='Iván · Rancho El Encino', email=primary_email,
        phone=primary_phone, password=primary_password, started=started,
    )
    saved_credentials = []
    people = []
    for index, (name, address, role) in enumerate(ACCOUNTS):
        email = f'{address}@example.test'
        phone = f'+120255501{index:02d}'
        password = secrets.token_urlsafe(24)
        people.append(new_account(user_model, name=name, email=email, phone=phone, password=password, started=started))
        saved_credentials.append({'correo': email, 'telefono': phone, 'perfil_demo': role, 'contrasena': password})

    admin_a, ctx.evaluator, admin_b, owner_b, owner_c, ctx.worker, ctx.veterinarian = people
    ctx.admins = [admin_a, admin_b]
    for admin, name in zip(ctx.admins, ('Altos del Encino', 'Valles del Mezquite'), strict=True):
        association = Association.objects.create(
            name=f'Asociación Ovina {name} · DEMO',
            description='Organización ficticia para mostrar el trabajo con ranchos y solicitudes ovinas.',
            created_by=admin, created_by_rule=RULE,
        )
        ctx.associations.append(association)
        link(admin, 'ASSOCIATION_ADMIN', started, association=association, principal=True)

    owners = (principal, owner_b, owner_c)
    for name, municipality, locality, owner_index in RANCHES:
        owner = owners[owner_index]
        ranch = Ranch.objects.create(
            name=f'Rancho {name} · DEMO', country='México', state='Jalisco', municipality=municipality,
            locality=locality, descriptive_location='Ubicación ficticia para la demostración.',
            official_owner=owner, **metadata(owner),
        )
        ctx.ranches.append(ranch)
        ctx.owners.append(owner)
        link(owner, 'OWNER', started, ranch=ranch, principal=True)

    P = PermissionCode
    for index in (0, 2):
        link(ctx.worker, 'WORKER', started, ranch=ctx.ranches[index], permissions={
            P.RANCH_READ, P.ANIMAL_READ, P.MEASUREMENT_READ, P.MEASUREMENT_CAPTURE,
            P.BIRTH_READ, P.HEALTH_READ, P.REPRODUCTION_READ,
        })
    for index in (0, 2, 4):
        link(ctx.veterinarian, 'PRIVATE_VET', started, ranch=ctx.ranches[index], permissions={
            P.RANCH_READ, P.ANIMAL_READ, P.HEALTH_READ, P.REPRODUCTION_READ,
            P.ISOLATION_READ, P.MEASUREMENT_READ, P.NUTRITION_READ,
        })
    return saved_credentials


def primary_identity():
    try:
        email = normalize_email(os.environ['OVI_DEMO_PRIMARY_EMAIL'])
        phone = normalize_phone(os.environ['OVI_DEMO_PRIMARY_PHONE'])
        password = os.environ['OVI_DEMO_PRIMARY_PASSWORD']
        validate_password(password)
    except (KeyError, ValidationError, ValueError) as exc:
        raise CommandError('Configura un correo, teléfono y contraseña principal válidos en las variables OVI_DEMO_PRIMARY.') from exc
    return email, phone, password


def check_target(expected):
    if not expected or os.environ.get('OVI_DEMO_SEED_DB_NAME') != expected:
        raise CommandError('OVI_DEMO_SEED_DB_NAME debe identificar la misma base exclusiva indicada en --database-name.')
    if connection.vendor != 'postgresql':
        raise CommandError('El seed requiere PostgreSQL.')
    with connection.cursor() as cursor:
        cursor.execute('SELECT current_database()')
        actual, = cursor.fetchone()
    if actual != expected:
        raise CommandError('La conexión no apunta a la base de demostración autorizada.')
    executor = MigrationExecutor(connection)
    if executor.migration_plan(executor.loader.graph.leaf_nodes()):
        raise CommandError('Aplica todas las migraciones antes de ejecutar el seed.')


class Command(BaseCommand):
    help = 'Genera el conjunto sintético integral en una base PostgreSQL dedicada y vacía.'

    def add_arguments(self, parser):
        parser.add_argument('--database-name', required=True)
        parser.add_argument('--confirm-demo', action='store_true')
        parser.add_argument('--seed', type=int, default=20261202)
        parser.add_argument('--as-of', type=date.fromisoformat, default=None)
        parser.add_argument('--credentials-file', type=Path, required=True)
        parser.add_argument('--evidence-bucket', help='Nombre exacto del bucket privado de demo para habilitar cargas de evidencia.')

    def handle(self, *args, **options):
        from apps.core.demo_seed_herd import seed_herds
        from apps.core.demo_seed_institution import finish_affiliations, seed_affiliations, seed_institution
        from apps.core.demo_seed_operations import seed_operations

        if not options['confirm_demo']:
            raise CommandError('Confirma que el destino es de demostración con --confirm-demo.')
        check_target(options['database_name'])
        today = options['as_of'] or timezone.localdate(timezone=ZONE)
        if today > timezone.localdate(timezone=ZONE):
            raise CommandError('La fecha de corte no puede estar en el futuro.')
        evidence_bucket = options['evidence_bucket']
        if evidence_bucket and (
            evidence_bucket != settings.EVIDENCE_S3_BUCKET
            or settings.EVIDENCE_STORAGE_BACKEND != 'apps.storage.backends.AlmacenS3'
        ):
            raise CommandError('El bucket indicado no coincide con el almacén S3 configurado para esta demo.')
        ctx = Context(today, datetime.combine(today, time.min, ZONE), Random(options['seed']), bool(evidence_bucket))
        primary = primary_identity()
        path = options['credentials_file'].resolve()
        repository = Path(settings.BASE_DIR).resolve()
        workspace = repository.parent if (repository.parent / 'OviWeb').is_dir() else repository
        if path.is_relative_to(workspace) or not path.parent.is_dir():
            raise CommandError('Usa un directorio privado existente fuera del workspace para las credenciales.')
        if os.name != 'nt' and path.parent.stat().st_mode & 0o077:
            raise CommandError('Restringe el directorio de credenciales al usuario que ejecuta el seed.')

        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError as exc:
            raise CommandError('No se pudo crear un archivo exclusivo para las credenciales de demo.') from exc

        models = domain_models()
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as credentials, transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(hashtext('oviapp-seed-demo-integral'))")
                if any(model._base_manager.exists() for model in models if model is not AnimalCatalogValue):
                    raise CommandError('La base ya contiene registros de negocio. Usa una base exclusiva vacía.')
                if evidence_bucket:
                    journal = path.with_suffix('.evidencias.jsonl')
                    try:
                        os.close(os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                    except OSError as exc:
                        raise CommandError('No se pudo crear un registro privado exclusivo para las evidencias.') from exc
                    ctx.evidence_journal = journal
                call_command('load_animal_catalog', stdout=self.stdout)
                with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=730)):
                    records = seed_memberships(ctx, *primary)
                self.stdout.write('Cuentas y ranchos preparados. Generando afiliaciones iniciales.')
                seed_affiliations(ctx)
                self.stdout.write('Generando hato, partos, genealogía y producción.')
                herds = seed_herds(ctx)
                if [len(herd) for herd in herds] != [120, 85, 70, 60, 45, 35, 25]:
                    raise CommandError('La distribución de ovinos difiere del escenario de demostración.')
                self.stdout.write('Generando sanidad, finanzas, nutrición y ofertas.')
                seed_operations(ctx, herds)
                self.stdout.write('Generando archivos institucionales, invitaciones y solicitudes.')
                finish_affiliations(ctx)
                seed_institution(ctx, herds)
                totals = {model._meta.label: model._base_manager.count() for model in models}
                json.dump(records, credentials, ensure_ascii=False, indent=2)
                credentials.write('\n')
                credentials.flush()
                os.fsync(credentials.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise

        self.stdout.write(json.dumps({
            'base': options['database_name'],
            'fecha_corte': ctx.today.isoformat(),
            'semilla': options['seed'],
            'totales': {name: total for name, total in sorted(totals.items()) if total},
            'escenarios': dict(ctx.stats),
        }, ensure_ascii=False, sort_keys=True))
