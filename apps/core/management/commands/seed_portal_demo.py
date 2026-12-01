"""A small, isolated dataset for a registered OviWeb account."""
import json
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.utils import timezone

from apps.accounts.access_policy import PermissionCode as P
from apps.animals.domain_models import AnimalCatalogValue
from apps.animals.models import Animal, EstanciaAnimal, FolioEstancia, Medicion
from apps.associations.models import Afiliacion, Association, Solicitud
from apps.associations.services import confirmar_baja, solicitar_baja
from apps.core.domain import ranch_today
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import metadata
from apps.reproduction.birth_requests import RequestInput, create as create_correction
from apps.reproduction.births import register_birth, submit
from apps.reproduction.serializers import BirthInput


RULE = 'seed_portal_demo'
BREED, COLOR = 'DEMO_PELIBUEY', 'DEMO_BLANCO'
INSTITUTIONAL_GRANTS = (
    P.RANCH_READ, P.ANIMAL_READ, P.BIRTH_READ, P.HEALTH_READ, P.FINANCE_VIEW,
    P.VINCULO_READ, P.VINCULO_MANAGE_INSTITUTIONAL_MEMBERS, P.AFFILIATION_RESOLVE,
    P.AFFILIATION_READ_SHARED, P.AFFILIATION_READ_FROZEN_ARCHIVE, P.CORRECTION_RESOLVE,
    P.EXPORT_READ_ALLOWED,
)
OWNER_GRANTS = (
    P.RANCH_READ, P.RANCH_MANAGE, P.VINCULO_READ, P.VINCULO_MANAGE_WORKERS, P.VINCULO_MANAGE_VETS,
    P.ANIMAL_READ, P.ANIMAL_CAPTURE, P.ANIMAL_EDIT_DIRECT, P.BIRTH_READ, P.BIRTH_CAPTURE,
    P.BIRTH_ATTACH_EVIDENCE, P.MEASUREMENT_READ, P.AFFILIATION_REQUEST, P.AFFILIATION_REQUEST_WITHDRAWAL,
    P.CORRECTION_REQUEST, P.EXPORT_READ_ALLOWED, P.EXPORT_EXECUTE, P.DATA_IMPORT,
    P.FINANCE_VIEW, P.FINANCE_CAPTURE, P.FINANCE_AUTHORIZE, P.FINANCE_CLOSE,
    P.NUTRITION_READ, P.NUTRITION_MANAGE_DRAFT,
)


class Command(BaseCommand):
    help = 'Carga ranchos y trámites sintéticos para una cuenta existente en una base PostgreSQL de demo.'

    def add_arguments(self, parser):
        parser.add_argument('--email', required=True, help='Correo de una cuenta activa ya registrada.')
        parser.add_argument('--database-name', required=True, help='Nombre exacto de la base PostgreSQL de demo.')
        parser.add_argument('--confirm-demo', action='store_true', help='Confirma que el destino es un entorno de prueba.')

    def handle(self, *args, **options):
        if not options['confirm_demo']:
            raise CommandError('Confirma que el destino es una base de demo con --confirm-demo.')
        email = options['email'].strip()
        try:
            validate_email(email)
        except ValidationError as exc:
            raise CommandError('Indica el correo válido de una cuenta ya registrada.') from exc
        connection = connections[DEFAULT_DB_ALIAS]
        if connection.vendor != 'postgresql':
            raise CommandError('La carga requiere PostgreSQL.')
        with connection.cursor() as cursor:
            cursor.execute('SELECT current_database()')
            database, = cursor.fetchone()
        if database != options['database_name']:
            raise CommandError('El nombre de la base conectada no coincide con --database-name.')

        User = get_user_model()
        with transaction.atomic():
            matches = list(User.objects.select_for_update().filter(email__iexact=email, is_active=True,
                status='ACTIVE').order_by('pk')[:2])
            if len(matches) != 1:
                raise CommandError('El correo debe corresponder a una única cuenta activa ya registrada.')
            demo = PortalDemo(matches[0])
            loaded = demo.create()

        self.stdout.write(json.dumps({
            'resultado': 'cargado' if loaded else 'ya_cargado', 'base': database,
            'asociaciones': [str(demo.id_for(key)) for key in ('association/north', 'association/south')],
            'rancho_propio': str(demo.id_for('ranch/home')),
            'afiliacion_archivada': str(demo.id_for('affiliation/archive')),
        }, ensure_ascii=False))


class PortalDemo:
    def __init__(self, account):
        self.account = account
        self.now = timezone.now()
        self.started = self.now - timedelta(days=14)

    def id_for(self, key):
        # Public routes require UUIDv4, while a seed needs the same identifier on every retry.
        digest = sha256(f'{RULE}:v1:{self.account.public_id}:{key}'.encode()).digest()
        return UUID(bytes=digest[:16], version=4)

    def create(self):
        north_id = self.id_for('association/north')
        previous = Association.objects.filter(pk=north_id).first()
        if previous is not None:
            if previous.created_by_rule != RULE or previous.created_by_id != self.account.pk:
                raise CommandError('El identificador reservado para la demo está ocupado.')
            # The anchor and all other rows share one transaction. Preserve decisions made since the seed.
            return False

        north = self.association('north', 'Asociación DEMO Sierra')
        south = self.association('south', 'Asociación DEMO Valle')
        for kind, code, label in (('BREED', BREED, 'Pelibuey DEMO'), ('COLOR', COLOR, 'Blanco DEMO')):
            catalog, _ = AnimalCatalogValue.objects.get_or_create(kind=kind, code=code, version='1.0', defaults={'label': label})
            if not catalog.active or catalog.label != label:
                raise CommandError('Un código de catálogo reservado para la demo está ocupado.')
        User = get_user_model()
        actor = User.objects.create_user(username=f'demo-{self.id_for("actor").hex}',
            public_id=self.id_for('actor'), nombre='Productora sintética DEMO')
        home = self.ranch('home', 'Rancho DEMO Mi Rebaño', self.account)
        sierra = self.ranch('sierra', 'Rancho DEMO La Sierra', actor)
        valle = self.ranch('valle', 'Rancho DEMO El Valle', actor)
        intake = self.ranch('intake', 'Rancho DEMO Agave', actor)
        leaving = self.ranch('leaving', 'Rancho DEMO Robles', actor)
        archive = self.ranch('archive', 'Rancho DEMO Encinos', actor)

        self.affiliation('sierra', sierra, north, actor)
        self.affiliation('valle', valle, south, actor)
        self.affiliation('intake', intake, north, actor, pending=True)
        leaving_affiliation = self.affiliation('leaving', leaving, north, actor)
        archive_affiliation = self.affiliation('archive', archive, north, actor)

        for ranch in (home, sierra, valle, intake, leaving, archive):
            self.animals(ranch)
        self.withdrawal(leaving_affiliation, actor)
        self.withdrawal(archive_affiliation, actor, archive=True)
        self.birth_reviews(sierra, actor)
        return True

    def affiliation(self, key, ranch, association, actor, *, pending=False):
        sections = ['IDENTIFICATION', 'INVENTORY', 'BIRTHS', 'FILIATION', 'PROCEDURES', 'HEALTH', 'FINANCE']
        terms = settings.AFFILIATION_TERMS_VERSION or 'demo-synthetic-v1'
        row = Afiliacion.objects.create(id=self.id_for(f'affiliation/{key}'), ranch=ranch,
            association=association, status='PENDING' if pending else 'ACTIVE', shared_sections=sections,
            terms_version=terms, requested_by=actor, requested_at=self.started - timedelta(hours=1),
            active_from=None if pending else self.started, **metadata(actor))
        resolution = {} if pending else {
            'status': 'APPROVED', 'decision': 'APPROVE', 'resolved_by': self.account,
            'resolved_at': self.started, 'resolution_reason': 'Incorporación de referencia para la demostración.',
        }
        Solicitud.objects.create(id=self.id_for(f'request/{key}'), kind='AFFILIATION', ranch=ranch,
            association=association, afiliacion=row, resource_version=row.version,
            requested_by=actor, requested_at=row.requested_at, **metadata(actor), **resolution,
            proposed_changes=[{'field': 'shared_sections', 'value': sections}, {'field': 'terms_version', 'value': terms}])
        return row

    def withdrawal(self, affiliation, actor, *, archive=False):
        result = solicitar_baja(actor=actor, rancho=affiliation.ranch, afiliacion_id=affiliation.pk,
            motivo='Solicitud sintética para comprobar el flujo de baja.', base_version=affiliation.version,
            operation_id=self.id_for(f'withdraw/{affiliation.pk}'))
        if archive:
            confirmar_baja(actor=self.account, asociacion=affiliation.association, solicitud_id=result.solicitud.pk,
                motivo='Confirmación sintética para comprobar el archivo institucional.',
                base_version=result.solicitud.version, operation_id=self.id_for(f'archive/{affiliation.pk}'))

    def association(self, key, name):
        association = Association.objects.create(id=self.id_for(f'association/{key}'), name=name,
            description='Datos sintéticos de demostración.', created_by=self.account, created_by_rule=RULE)
        Vinculo.objects.create(user=self.account, scope_type='ASSOCIATION', association=association,
            profile='ASSOCIATION_ADMIN', profile_version='1.1', permissions=[grant.value for grant in INSTITUTIONAL_GRANTS],
            valid_from=self.now, principal=True, **metadata(self.account))
        return association

    def ranch(self, key, name, owner):
        ranch = Ranch.objects.create(id=self.id_for(f'ranch/{key}'), name=name, country='México', state='Jalisco',
            municipality='Municipio DEMO', locality='Localidad DEMO', descriptive_location='Ubicación ficticia',
            official_owner=owner, **metadata(owner))
        Vinculo.objects.create(user=owner, scope_type='RANCH', ranch=ranch, profile='OWNER', profile_version='1.1',
            permissions=[grant.value for grant in OWNER_GRANTS], valid_from=self.started, principal=True, **metadata(owner))
        return ranch

    def animals(self, ranch):
        owner, today = ranch.official_owner, ranch_today(ranch)
        for number, sex in enumerate(('FEMALE', 'FEMALE', 'MALE'), start=1):
            animal = Animal.objects.create(id=self.id_for(f'animal/{ranch.pk}/{number}'), sex=sex, breed_code=BREED,
                color_code=COLOR, registry_status='COMPLETE', registered_at=self.started,
                birth_date=today - timedelta(days=480 + number), **metadata(owner))
            stay = EstanciaAnimal.objects.create(animal=animal, ranch=ranch, entry_date=today - timedelta(days=30),
                entry_reason='PURCHASE', custodian=owner, **metadata(owner))
            FolioEstancia.objects.create(estancia=stay, ranch=ranch, folio=f'DEMO-{number:02}',
                valid_from=self.started, **metadata(owner))
            Medicion.objects.create(animal=animal, stay=stay, type='WEIGHT', value=32 + number, unit='kg',
                effective_date=today - timedelta(days=2), responsible=owner, **metadata(owner))

    def birth_values(self, ranch, mother, folio, label, actor):
        serializer = BirthInput(data={
            'operation_id': str(self.id_for(f'birth-operation/{label}')), 'madre_id': str(mother.pk),
            'fecha_efectiva': ranch_today(ranch).isoformat(), 'hora_efectiva': '17:00:00Z',
            'responsable_id': str(actor.public_id), 'motivo_sin_gestacion': 'Gestación no documentada en este ejemplo sintético.',
            'crias': [{
                'client_ref': str(self.id_for(f'birth-child/{label}')), 'folio': folio,
                'condicion_nacimiento': 'LIVE', 'sexo': 'FEMALE', 'raza_codigo': BREED,
                'color_codigo': COLOR, 'peso_nacimiento_kg': 3.4,
                'padre': {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Padre sin registro en el ejemplo sintético.'},
            }],
        })
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def birth_reviews(self, ranch, actor):
        mother, second = (Animal.objects.get(pk=self.id_for(f'animal/{ranch.pk}/{number}')) for number in (1, 2))
        device = self.id_for('synthetic-device')
        original = self.birth_values(ranch, mother, 'DEMO-CRIA-01', 'first', actor)
        _, birth, _ = register_birth(actor, ranch, mother, original, device, actor, [], operation_id=original['operation_id'])
        for target, folio, label in ((mother, 'DEMO-DUP-01', 'duplicate'), (second, 'DEMO-CAP-01', 'institutional')):
            values = self.birth_values(ranch, target, folio, label, actor)
            submit(actor, ranch.pk, values, device, str(self.id_for(f'birth-request/{label}')))
        correction = RequestInput(data={
            'operation_id': str(self.id_for('birth-correction-operation')), 'kind': 'BIRTH_CORRECTION',
            'resource_id': str(birth.pk), 'resource_version': birth.version,
            'proposed_changes': [{'field': 'hora_efectiva', 'value': '18:00:00Z'}],
            'motivo': 'La ficha de demostración registra un ajuste en la hora del parto.',
            'sin_evidencia_motivo': 'El conjunto sintético no contiene archivos de evidencia.',
        })
        correction.is_valid(raise_exception=True)
        create_correction(actor, ranch.pk, correction.validated_data, str(self.id_for('birth-correction-request')))
