"""Pruebas de API-005: registro de cuentas y verificación de teléfono/correo.

Se ejecutan contra PostgreSQL real. El reloj del servicio se controla con
``unittest.mock.patch`` sobre ``apps.accounts.services.now``; la entrega de códigos
usa un buzón en memoria que solo existe en esta suite.
"""

import logging
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as dt_timezone
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.models import Auditoria, Ranch, Vinculo
from apps.core.tests import APIAssertions

from . import services
from .delivery import DeliveryUnavailable, EntregaCodigo, EntregaConsola
from .models import DesafioVerificacion, RegistroOrigen, User
from .origin import origin_key
from .settings_checks import check_privacy_notice_version


class EntregaMemoria(EntregaCodigo):
    """Buzón de pruebas: permite leer el código como lo haría su destinatario."""

    lock = threading.Lock()
    outbox = []

    def available(self):
        return True

    def send(self, *, channel, destination, code):
        with self.lock:
            self.outbox.append({'channel': channel, 'destination': destination, 'code': code})

    @classmethod
    def last_code(cls):
        with cls.lock:
            return cls.outbox[-1]['code']

    @classmethod
    def clear(cls):
        with cls.lock:
            cls.outbox.clear()


NOTICE = 'aviso-2026-11-qa'
MEMORY = 'apps.accounts.tests.EntregaMemoria'
PASSWORD = 'frase de prueba larga y segura'
PHONE = '+523312345678'
OTHER_PHONE = '+525512345678'
T0 = datetime(2026, 11, 20, 18, 0, 0, tzinfo=dt_timezone.utc)

REGISTER_URL = '/api/v1/auth/register/'
PHONE_URL = '/api/v1/auth/phone-verifications/'
EMAIL_URL = '/api/v1/auth/email-verifications/'


def confirm_url(challenge_id):
    return f'/api/v1/auth/verifications/{challenge_id}/confirm/'


def payload(**changes):
    data = {
        'nombre': 'Productora QA',
        'telefono': PHONE,
        'email': 'productora.qa@ejemplo.mx',
        'password': PASSWORD,
        'privacy_notice_version': NOTICE,
        'privacy_accepted': True,
    }
    data.update(changes)
    return data


class Clock:
    """Reloj controlado del servicio."""

    def __init__(self, start=T0):
        self.current = start

    def __call__(self):
        return self.current

    def advance(self, **delta):
        self.current += timedelta(**delta)

    def set(self, value):
        self.current = value


def phone_number(index):
    """Teléfonos ficticios válidos y distintos (+52 33 1234 NNNN)."""
    return f'+52331234{index:04d}'


def make_challenge(user, channel='PHONE', code='123456', created=None):
    """Desafío creado directamente (sin límites de envío) para pruebas de confirmación."""
    created = created or timezone.now()
    challenge_id = uuid.uuid4()
    contact = user.phone if channel == 'PHONE' else user.email
    return DesafioVerificacion.objects.create(
        id=challenge_id, user=user, channel=channel,
        destination_hash=services.destination_fingerprint(channel, contact),
        code_hash=services.code_fingerprint(challenge_id, code),
        created_at=created, expires_at=created + timedelta(minutes=10), origin_hash='0' * 64,
    )


def make_user(phone=PHONE, email='ana.qa@ejemplo.mx', **extra):
    return User.objects.create_user(
        nombre=extra.pop('nombre', 'Ana QA'), phone=phone, email=email, password=PASSWORD, **extra,
    )


class _ListHandler(logging.Handler):
    def __init__(self, records):
        super().__init__(level=logging.DEBUG)
        self.records = records

    def emit(self, record):
        self.records.append(f'{record.name}: {record.getMessage()}')
        if record.exc_info:
            self.records.append(''.join(traceback.format_exception(*record.exc_info)))


@contextmanager
def capture_logs():
    """Captura todo lo que cualquier logger escribiría, con su traza si la hay."""
    records = []
    root = logging.getLogger()
    handler = _ListHandler(records)
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)


def assert_utc(test, value):
    test.assertIsInstance(value, str)
    test.assertTrue(value.endswith('Z'), value)


@override_settings(PRIVACY_NOTICE_VERSION=NOTICE, VERIFICATION_DELIVERY_BACKEND=MEMORY, REGISTRATION_RATE_LIMIT_PER_HOUR=10)
class RegisterTests(APIAssertions, TestCase):
    def setUp(self):
        self.client = APIClient()
        clock_patch = patch('apps.accounts.services.now', Clock())
        self.clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def register(self, data=None, **extra):
        return self.client.post(REGISTER_URL, payload() if data is None else data, format='json', **extra)

    def test_route_is_versioned_under_v1(self):
        self.assertEqual(reverse('v1:auth-register'), REGISTER_URL)

    def test_happy_path_returns_exact_own_user(self):
        response = self.register()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response['Cache-Control'], 'no-store')
        body = response.json()
        self.assertEqual(set(body), {'success', 'data', 'meta'})
        self.assertIs(body['success'], True)
        self.assertEqual(body['meta'], {'request_id': response['X-Request-ID']})
        data = body['data']
        self.assertEqual(set(data), {
            'id', 'version', 'created_at', 'updated_at', 'nombre', 'telefono', 'email',
            'phone_verified', 'email_verified', 'memberships',
        })
        user = User.objects.get()
        self.assertEqual(data['id'], str(user.public_id))
        self.assertEqual(str(uuid.UUID(data['id'])), data['id'])
        self.assertNotEqual(data['id'], str(user.pk))
        self.assertEqual(data['version'], 1)
        assert_utc(self, data['created_at'])
        assert_utc(self, data['updated_at'])
        self.assertEqual(data['created_at'], '2026-11-20T18:00:00Z')
        self.assertEqual(data['nombre'], 'Productora QA')
        self.assertEqual(data['telefono'], PHONE)
        self.assertEqual(data['email'], 'productora.qa@ejemplo.mx')
        self.assertIs(data['phone_verified'], False)
        self.assertIs(data['email_verified'], False)
        self.assertEqual(data['memberships'], [])

        # Identidad y consentimiento fijados por el servidor.
        self.assertEqual(user.privacy_notice_version, NOTICE)
        self.assertEqual(user.privacy_accepted_at, T0)
        self.assertEqual(user.status, 'ACTIVE')
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.username.startswith('u_'))
        self.assertNotIn('Productora', user.username)
        # Sin sesión: no se emite cookie de sesión.
        self.assertNotIn('sessionid', response.cookies)
        self.assertEqual(Vinculo.objects.count(), 0)
        audit = Auditoria.objects.get(resource_id=user.public_id)
        self.assertEqual((audit.action, audit.actor_id, audit.after_version), ('CREATE', user.pk, 1))

    def test_password_is_hashed_and_never_returned(self):
        response = self.register()
        user = User.objects.get()
        self.assertNotContains(response, PASSWORD, status_code=201)
        self.assertNotContains(response, user.password, status_code=201)
        self.assertNotContains(response, 'password', status_code=201)
        self.assertNotEqual(user.password, PASSWORD)
        self.assertTrue(user.password.startswith('pbkdf2_sha256$'))
        self.assertTrue(user.check_password(PASSWORD))

    def test_password_is_not_trimmed(self):
        password = '  frase con espacios de borde  '
        self.assertEqual(self.register(payload(password=password)).status_code, 201)
        user = User.objects.get()
        self.assertTrue(user.check_password(password))
        self.assertFalse(user.check_password(password.strip()))

    def test_each_required_field_missing(self):
        for name in payload():
            with self.subTest(field=name):
                data = payload()
                del data[name]
                error = self.assert_api_error(self.register(data), 400, 'VALIDATION_ERROR')
                self.assertIn({'field': name, 'code': 'REQUIRED', 'message': 'Este dato es obligatorio.'}, error['details'])
        self.assertEqual(User.objects.count(), 0)

    def test_extra_fields_are_rejected(self):
        for name, value in (
            ('profile', 'OWNER'), ('permissions', ['animals.view']), ('is_staff', True),
            ('is_superuser', True), ('phone_verified', True), ('id', str(uuid.uuid4())), ('status', 'ACTIVE'),
        ):
            with self.subTest(field=name):
                response = self.register(payload(**{name: value}))
                error = self.assert_api_error(response, 400, 'VALIDATION_ERROR')
                self.assertEqual(error['details'], [
                    {'field': name, 'code': 'INVALID_VALUE', 'message': 'El valor no está permitido.'},
                ])
                self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(User.objects.count(), 0)

    def test_body_must_be_an_object(self):
        self.assert_api_error(self.client.post(REGISTER_URL, [payload()], format='json'), 400, 'VALIDATION_ERROR')
        self.assert_api_error(
            self.client.post(REGISTER_URL, '{"nombre":', content_type='application/json'), 400, 'INVALID_REQUEST',
        )

    def test_privacy_acceptance_must_be_boolean_true(self):
        for value, code in ((False, 'INVALID_VALUE'), ('true', 'INVALID_FORMAT'), (1, 'INVALID_FORMAT'), (None, 'INVALID_FORMAT')):
            with self.subTest(value=value):
                error = self.assert_api_error(self.register(payload(privacy_accepted=value)), 400, 'VALIDATION_ERROR')
                self.assertEqual([(d['field'], d['code']) for d in error['details']], [('privacy_accepted', code)])
        self.assertEqual(User.objects.count(), 0)

    def test_privacy_notice_version_must_be_current(self):
        for value in ('aviso-anterior', NOTICE + ' ', NOTICE.upper()):
            with self.subTest(value=value):
                error = self.assert_api_error(self.register(payload(privacy_notice_version=value)), 400, 'VALIDATION_ERROR')
                self.assertEqual([(d['field'], d['code']) for d in error['details']], [('privacy_notice_version', 'INVALID_VALUE')])
        self.assertEqual(User.objects.count(), 0)

    def test_without_configured_notice_no_account_is_created(self):
        for value in ('', '   '):
            with self.subTest(value=value), override_settings(PRIVACY_NOTICE_VERSION=value):
                response = self.register()
                self.assertEqual(self.assert_api_error(response, 503, 'SERVICE_UNAVAILABLE')['details'], [])
                self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(User.objects.count(), 0)

    def test_phone_validation_and_normalization(self):
        for value in (
            '3312345678', '523312345678', '+1234', '+52abc', '+523312345678901', '+5215512345678', '',
            ' +523312345678', '+523312345678\x00', '+523312345678 ext. 99', '+523312345678x99',
            '+５２3312345678', '+52.33.1234.5678', '+52\t3312345678',
        ):
            with self.subTest(value=value):
                error = self.assert_api_error(self.register(payload(telefono=value)), 400, 'VALIDATION_ERROR')
                self.assertEqual(error['details'][0]['field'], 'telefono')
                self.assertIn(error['details'][0]['code'], {'INVALID_FORMAT', 'REQUIRED'})
        error = self.assert_api_error(self.register(payload(telefono=523312345678)), 400, 'VALIDATION_ERROR')
        self.assertEqual(error['details'][0], {'field': 'telefono', 'code': 'INVALID_FORMAT', 'message': 'El formato o tipo del dato es incorrecto.'})
        self.assertEqual(User.objects.count(), 0)

        response = self.register(payload(telefono='+52 33 1234-5678'))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['data']['telefono'], PHONE)
        self.assertEqual(User.objects.get().phone, PHONE)

    def test_email_validation_and_domain_lowercase(self):
        for value in (
            'sin-arroba', 'ana@', '@ejemplo.mx', 12,
            # Unicode equivalente: signo Kelvin, s larga, dominio no ASCII y control.
            'K@ejemplo.mx', 'ſ@ejemplo.mx', 'ana@ejémplo.mx', 'ana\x00@ejemplo.mx',
        ):
            with self.subTest(value=value):
                error = self.assert_api_error(self.register(payload(email=value)), 400, 'VALIDATION_ERROR')
                self.assertEqual([(d['field'], d['code']) for d in error['details']], [('email', 'INVALID_FORMAT')])
        error = self.assert_api_error(self.register(payload(email='a' * 244 + '@ejemplo.mx')), 400, 'VALIDATION_ERROR')
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [('email', 'OUT_OF_RANGE')])
        self.assertEqual(User.objects.count(), 0)
        response = self.register(payload(email='Ana.QA@Ejemplo.MX'))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['data']['email'], 'Ana.QA@ejemplo.mx')

    def test_name_limits(self):
        for value, code in (
            ('A', 'OUT_OF_RANGE'), ('x' * 121, 'OUT_OF_RANGE'), ('   ', 'REQUIRED'), (12, 'INVALID_FORMAT'),
            ('​​​', 'INVALID_FORMAT'), ('Ana\x07QA', 'INVALID_FORMAT'), ('Ana QA', 'INVALID_FORMAT'),
        ):
            with self.subTest(value=value):
                error = self.assert_api_error(self.register(payload(nombre=value)), 400, 'VALIDATION_ERROR')
                self.assertEqual([(d['field'], d['code']) for d in error['details']], [('nombre', code)])
        response = self.register(payload(nombre='  Ana  '))
        self.assertEqual(response.json()['data']['nombre'], 'Ana')

    def test_password_lengths(self):
        base = 'frase-segura-de-prueba-' * 6
        for length, status in ((14, 400), (15, 201), (128, 201), (129, 400)):
            with self.subTest(length=length):
                password = base[:length]
                self.assertEqual(len(password), length)
                response = self.register(payload(password=password, email=f'qa{length}@ejemplo.mx'))
                self.assertEqual(response.status_code, status)
                if status == 400:
                    error = self.assert_api_error(response, 400, 'VALIDATION_ERROR')
                    self.assertEqual([(d['field'], d['code']) for d in error['details']], [('password', 'OUT_OF_RANGE')])
        self.assertEqual(User.objects.count(), 2)

    def test_common_numeric_and_similar_passwords_are_rejected(self):
        for password in ('1q2w3e4r5t6y7u8i', '123456789012345678', 'productora.qa@ejemplo.mx', ' ' * 20, '\t \n' * 6):
            with self.subTest(password=password):
                error = self.assert_api_error(self.register(payload(password=password)), 400, 'VALIDATION_ERROR')
                self.assertEqual([(d['field'], d['code']) for d in error['details']], [('password', 'INVALID_VALUE')])
                self.assertNotContains(self.register(payload(password=password)), password, status_code=400)
        self.assertEqual(User.objects.count(), 0)

    def test_same_phone_and_email_create_distinct_accounts_with_same_shape(self):
        first = self.register()
        # Aunque el contacto ya esté verificado por otra cuenta, el registro no lo revela.
        User.objects.update(phone_verified=True, phone_verified_at=T0, email_verified=True, email_verified_at=T0)
        second = self.register()
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        a, b = first.json()['data'], second.json()['data']
        self.assertEqual(set(a), set(b))
        self.assertEqual({k: type(v) for k, v in a.items()}, {k: type(v) for k, v in b.items()})
        self.assertNotEqual(a['id'], b['id'])
        self.assertEqual((b['telefono'], b['email']), (a['telefono'], a['email']))
        self.assertIs(b['phone_verified'], False)
        self.assertEqual(User.objects.filter(phone=PHONE).count(), 2)

    def test_rate_limit_by_origin_with_retry_after(self):
        with override_settings(REGISTRATION_RATE_LIMIT_PER_HOUR=2):
            origin = {'REMOTE_ADDR': '203.0.113.7'}
            self.assertEqual(self.register(**origin).status_code, 201)
            self.clock.advance(minutes=10)
            self.assertEqual(self.register(**origin).status_code, 201)
            self.clock.advance(minutes=5)
            response = self.register(**origin)
            self.assert_api_error(response, 429, 'RATE_LIMITED')
            self.assertEqual(response['Retry-After'], str(45 * 60))
            self.assertEqual(response['Cache-Control'], 'no-store')
            self.assertEqual(User.objects.count(), 2)
            # Otro origen no queda afectado.
            self.assertEqual(self.register(REMOTE_ADDR='203.0.113.8').status_code, 201)
            # El límite es una ventana móvil, no un bloqueo permanente.
            self.clock.set(T0 + timedelta(hours=1))
            self.assertEqual(self.register(**origin).status_code, 201)

    def test_origin_ip_is_not_stored_in_clear(self):
        ip = '198.51.100.23'
        with capture_logs() as records:
            self.assertEqual(self.register(REMOTE_ADDR=ip).status_code, 201)
        row = RegistroOrigen.objects.get()
        self.assertEqual(len(row.origin_hash), 64)
        self.assertNotIn(ip, row.origin_hash)
        self.assertEqual(row.origin_hash, services.origin_fingerprint(ip))
        with connection.cursor() as cursor:
            for table in (RegistroOrigen._meta.db_table, User._meta.db_table, Auditoria._meta.db_table):
                cursor.execute(f'SELECT * FROM {connection.ops.quote_name(table)}')
                self.assertNotIn(ip, repr(cursor.fetchall()))
        cursor_dump = repr(list(Auditoria.objects.values()))
        for secret in (ip, PHONE, 'productora.qa', PASSWORD):
            self.assertNotIn(secret, cursor_dump)
            self.assertNotIn(secret, '\n'.join(records))

    def test_only_post_is_allowed(self):
        response = self.client.get(REGISTER_URL)
        self.assert_api_error(response, 405, 'METHOD_NOT_ALLOWED')


@override_settings(VERIFICATION_DELIVERY_BACKEND=MEMORY)
class ChallengeTests(APIAssertions, TestCase):
    def setUp(self):
        EntregaMemoria.clear()
        self.clock = Clock()
        clock_patch = patch('apps.accounts.services.now', self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.user = make_user()
        self.client = self.client_for(self.user)

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def request_phone(self, client=None, value=PHONE, **extra):
        return (client or self.client).post(PHONE_URL, {'telefono': value}, format='json', **extra)

    def request_email(self, client=None, value='ana.qa@ejemplo.mx', **extra):
        return (client or self.client).post(EMAIL_URL, {'email': value}, format='json', **extra)

    def confirm(self, challenge_id, code, client=None):
        return (client or self.client).post(confirm_url(challenge_id), {'code': code}, format='json')

    def new_challenge(self, **kwargs):
        response = self.request_phone(**kwargs)
        self.assertEqual(response.status_code, 202, response.content)
        return response.json()['data']['challenge_id'], EntregaMemoria.last_code()

    def test_request_returns_202_without_code(self):
        response = self.request_phone()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response['Cache-Control'], 'no-store')
        body = response.json()
        self.assertEqual(body['meta'], {'request_id': response['X-Request-ID']})
        data = body['data']
        self.assertEqual(set(data), {'challenge_id', 'status', 'expires_at'})
        self.assertEqual(data['status'], 'PENDING')
        self.assertEqual(data['expires_at'], '2026-11-20T18:10:00Z')
        code = EntregaMemoria.last_code()
        self.assertRegex(code, r'^[0-9]{6}$')
        self.assertNotContains(response, code, status_code=202)
        self.assertNotContains(response, PHONE, status_code=202)
        self.assertEqual(EntregaMemoria.outbox[-1]['destination'], PHONE)

    def test_only_code_fingerprint_is_stored(self):
        challenge_id, code = self.new_challenge(REMOTE_ADDR='192.0.2.44')
        challenge = DesafioVerificacion.objects.get(pk=challenge_id)
        self.assertEqual(challenge.code_hash, services.code_fingerprint(challenge.id, code))
        self.assertNotEqual(challenge.code_hash, code)
        self.assertEqual(challenge.destination_hash, services.destination_fingerprint('PHONE', PHONE))
        self.assertEqual((challenge.created_at, challenge.expires_at), (T0, T0 + timedelta(minutes=10)))
        with connection.cursor() as cursor:
            cursor.execute(f'SELECT * FROM {connection.ops.quote_name(DesafioVerificacion._meta.db_table)}')
            dump = repr(cursor.fetchall())
        hashes = (challenge.code_hash, challenge.destination_hash, challenge.origin_hash)
        for value in hashes:
            dump = dump.replace(value, '')
        self.assertNotIn(code, dump)
        self.assertNotIn('192.0.2.44', dump)
        self.assertNotIn(PHONE, dump)
        self.assertNotIn(PHONE[1:], dump)

    def test_resend_requires_60_seconds(self):
        self.new_challenge()
        self.clock.advance(seconds=30)
        response = self.request_phone()
        self.assert_api_error(response, 429, 'RATE_LIMITED')
        self.assertEqual(response['Retry-After'], '30')
        self.assertEqual(DesafioVerificacion.objects.count(), 1)
        self.clock.advance(seconds=30)
        self.assertEqual(self.request_phone().status_code, 202)

    def test_sixth_send_in_an_hour_is_limited_until_the_window_moves(self):
        for _ in range(5):
            self.new_challenge()
            self.clock.advance(seconds=60)
        response = self.request_phone()
        self.assert_api_error(response, 429, 'RATE_LIMITED')
        self.assertEqual(response['Retry-After'], str(3600 - 300))
        self.assertEqual(DesafioVerificacion.objects.count(), 5)
        # El rechazo no extiende la espera: no hay bloqueo permanente.
        self.clock.set(T0 + timedelta(hours=1))
        self.assertEqual(self.request_phone().status_code, 202)

    def test_hourly_limit_counts_every_channel_of_the_account(self):
        for index in range(5):
            response = self.request_phone() if index % 2 == 0 else self.request_email()
            self.assertEqual(response.status_code, 202)
            self.clock.advance(seconds=60)
        self.assert_api_error(self.request_email(), 429, 'RATE_LIMITED')

    def test_hourly_limit_by_origin_is_independent_of_account(self):
        origin = {'REMOTE_ADDR': '203.0.113.50'}
        for index in range(5):
            other = make_user(phone=phone_number(index), email=f'qa{index}@ejemplo.mx')
            self.assertEqual(self.request_phone(self.client_for(other), value=other.phone, **origin).status_code, 202)
        late = make_user(phone=phone_number(99), email='tarde@ejemplo.mx')
        response = self.request_phone(self.client_for(late), value=late.phone, **origin)
        self.assert_api_error(response, 429, 'RATE_LIMITED')
        self.assertEqual(response['Retry-After'], '3600')
        self.assertEqual(
            self.request_phone(self.client_for(late), value=late.phone, REMOTE_ADDR='203.0.113.51').status_code, 202,
        )

    def test_new_code_invalidates_previous(self):
        first_id, first_code = self.new_challenge()
        self.clock.advance(seconds=60)
        second_id, second_code = self.new_challenge()
        self.assertEqual(DesafioVerificacion.objects.get(pk=first_id).status, 'SUPERSEDED')
        self.assert_api_error(self.confirm(first_id, first_code), 400, 'VALIDATION_ERROR')
        self.assertEqual(self.confirm(second_id, second_code).status_code, 200)

    def test_expiry_boundary_is_ten_minutes(self):
        challenge_id, code = self.new_challenge()
        self.clock.set(T0 + timedelta(minutes=10))
        self.assert_api_error(self.confirm(challenge_id, code), 400, 'VALIDATION_ERROR')

        self.clock.set(T0 + timedelta(minutes=11))
        challenge_id, code = self.new_challenge()
        self.clock.advance(minutes=10, microseconds=-1)
        self.assertEqual(self.confirm(challenge_id, code).status_code, 200)

    def test_five_failures_lock_the_challenge(self):
        challenge_id, code = self.new_challenge()
        wrong = '000000' if code != '000000' else '111111'
        for attempt in range(1, 6):
            self.assert_api_error(self.confirm(challenge_id, wrong), 400, 'VALIDATION_ERROR')
            challenge = DesafioVerificacion.objects.get(pk=challenge_id)
            self.assertEqual(challenge.attempts, attempt)
        self.assertEqual(challenge.status, 'LOCKED')
        self.assert_api_error(self.confirm(challenge_id, code), 400, 'VALIDATION_ERROR')
        self.assertEqual(DesafioVerificacion.objects.get(pk=challenge_id).attempts, 5)
        self.user.refresh_from_db()
        self.assertFalse(self.user.phone_verified)

    def test_code_is_single_use(self):
        challenge_id, code = self.new_challenge()
        self.assertEqual(self.confirm(challenge_id, code).status_code, 200)
        self.assert_api_error(self.confirm(challenge_id, code), 400, 'VALIDATION_ERROR')

    def test_all_rejections_share_the_same_generic_error(self):
        errors = []
        # Incorrecto.
        challenge_id, code = self.new_challenge()
        wrong = '000000' if code != '000000' else '111111'
        errors.append(self.assert_api_error(self.confirm(challenge_id, wrong), 400, 'VALIDATION_ERROR'))
        # Bloqueado.
        for _ in range(4):
            self.confirm(challenge_id, wrong)
        errors.append(self.assert_api_error(self.confirm(challenge_id, code), 400, 'VALIDATION_ERROR'))
        # Vencido.
        self.clock.advance(minutes=2)
        challenge_id, code = self.new_challenge()
        self.clock.advance(minutes=10)
        errors.append(self.assert_api_error(self.confirm(challenge_id, code), 400, 'VALIDATION_ERROR'))
        # Sustituido.
        old_id, old_code = self.new_challenge()
        self.clock.advance(seconds=60)
        self.new_challenge()
        errors.append(self.assert_api_error(self.confirm(old_id, old_code), 400, 'VALIDATION_ERROR'))
        # Usado.
        email_response = self.request_email()
        email_id, email_code = email_response.json()['data']['challenge_id'], EntregaMemoria.last_code()
        self.assertEqual(self.confirm(email_id, email_code).status_code, 200)
        errors.append(self.assert_api_error(self.confirm(email_id, email_code), 400, 'VALIDATION_ERROR'))

        self.assertEqual(len(errors), 5)
        for error in errors:
            self.assertEqual(error, {
                'code': 'VALIDATION_ERROR',
                'message': 'Corrige los datos indicados.',
                'details': [{'field': 'code', 'code': 'INVALID_VALUE', 'message': 'El valor no está permitido.'}],
            })

    def test_challenge_of_another_account_is_not_found(self):
        challenge_id, code = self.new_challenge()
        intruder = make_user(phone=OTHER_PHONE, email='intruso@ejemplo.mx')
        foreign = self.assert_api_error(self.confirm(challenge_id, code, self.client_for(intruder)), 404, 'NOT_FOUND')
        missing = self.assert_api_error(self.confirm(uuid.uuid4(), code, self.client_for(intruder)), 404, 'NOT_FOUND')
        self.assertEqual(foreign, missing)
        self.assertEqual(foreign['details'], [])
        challenge = DesafioVerificacion.objects.get(pk=challenge_id)
        self.assertEqual((challenge.status, challenge.attempts), ('PENDING', 0))
        intruder.refresh_from_db()
        self.assertFalse(intruder.phone_verified)

    def test_value_must_match_declared_contact(self):
        error = self.assert_api_error(self.request_phone(value=OTHER_PHONE), 400, 'VALIDATION_ERROR')
        self.assertEqual(error['details'], [{'field': 'telefono', 'code': 'INVALID_VALUE', 'message': 'El valor no está permitido.'}])
        error = self.assert_api_error(self.request_email(value='otra@ejemplo.mx'), 400, 'VALIDATION_ERROR')
        self.assertEqual(error['details'][0]['field'], 'email')
        self.assertEqual(DesafioVerificacion.objects.count(), 0)
        # Formato normalizado y dominio sin distinción de mayúsculas sí coinciden.
        self.assertEqual(self.request_phone(value='+52 33 1234 5678').status_code, 202)
        self.assertEqual(self.request_email(value='ANA.QA@EJEMPLO.MX').status_code, 202)

    def test_request_rejects_unknown_fields_and_bad_code_format(self):
        response = self.client.post(PHONE_URL, {'telefono': PHONE, 'code': '123456'}, format='json')
        self.assert_api_error(response, 400, 'VALIDATION_ERROR')
        challenge_id, _ = self.new_challenge()
        for body in ({'code': 123456}, {'code': ''}, {}, {'code': '1' * 129}, {'code': '123456', 'bypass': True}):
            with self.subTest(body=body):
                self.assert_api_error(self.client.post(confirm_url(challenge_id), body, format='json'), 400, 'VALIDATION_ERROR')
        # Un formato inválido no consume intentos.
        self.assertEqual(DesafioVerificacion.objects.get(pk=challenge_id).attempts, 0)

    def test_already_verified_contact_is_a_state_conflict(self):
        challenge_id, code = self.new_challenge()
        self.assertEqual(self.confirm(challenge_id, code).status_code, 200)
        self.clock.advance(seconds=60)
        self.assert_api_error(self.request_phone(), 409, 'STATE_CONFLICT')
        self.assertEqual(DesafioVerificacion.objects.count(), 1)

    def test_unavailable_delivery_returns_503_without_challenge_or_limit(self):
        with override_settings(VERIFICATION_DELIVERY_BACKEND='apps.accounts.delivery.EntregaNoDisponible'):
            for _ in range(7):
                response = self.request_phone()
                self.assertEqual(self.assert_api_error(response, 503, 'SERVICE_UNAVAILABLE')['details'], [])
                self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(DesafioVerificacion.objects.count(), 0)
        self.assertEqual(self.request_phone().status_code, 202)

    def test_console_delivery_refuses_without_debug(self):
        with override_settings(DEBUG=False):
            self.assertFalse(EntregaConsola().available())
            with self.assertRaises(DeliveryUnavailable), self.assertLogs('apps.accounts.delivery', 'ERROR'):
                EntregaConsola().send(channel='PHONE', destination=PHONE, code='123456')
            with override_settings(VERIFICATION_DELIVERY_BACKEND='apps.accounts.delivery.EntregaConsola'):
                self.assert_api_error(self.request_phone(), 503, 'SERVICE_UNAVAILABLE')
        self.assertEqual(DesafioVerificacion.objects.count(), 0)

    def test_console_delivery_in_debug_logs_code_with_masked_destination(self):
        with override_settings(DEBUG=True, VERIFICATION_DELIVERY_BACKEND='apps.accounts.delivery.EntregaConsola'):
            with self.assertLogs('apps.accounts.delivery', 'WARNING') as logs:
                response = self.request_phone()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn(PHONE, logs.output[0])
        self.assertRegex(logs.output[0], r'[0-9]{6}$')

    def test_suspended_or_closed_accounts_cannot_request_or_confirm(self):
        challenge_id, code = self.new_challenge()
        for status in ('SUSPENDED', 'CLOSED'):
            with self.subTest(status=status):
                User.objects.filter(pk=self.user.pk).update(status=status)
                self.clock.advance(seconds=60)
                self.assert_api_error(self.request_phone(), 403, 'PERMISSION_DENIED')
                self.assert_api_error(self.confirm(challenge_id, code), 403, 'PERMISSION_DENIED')
        challenge = DesafioVerificacion.objects.get(pk=challenge_id)
        self.assertEqual((challenge.status, challenge.attempts), ('PENDING', 0))

    def test_unauthenticated_requests_are_rejected_with_bearer_challenge(self):
        anonymous = APIClient()
        phone_response = self.request_phone(anonymous)
        self.assert_api_error(phone_response, 401, 'AUTHENTICATION_REQUIRED')
        self.assertEqual(phone_response['WWW-Authenticate'], 'Bearer')
        confirm_response = self.confirm(uuid.uuid4(), '123456', anonymous)
        self.assert_api_error(confirm_response, 401, 'AUTHENTICATION_REQUIRED')
        self.assertEqual(confirm_response['WWW-Authenticate'], 'Bearer')
        self.assertEqual(DesafioVerificacion.objects.count(), 0)


@override_settings(PRIVACY_NOTICE_VERSION=NOTICE, VERIFICATION_DELIVERY_BACKEND=MEMORY)
class VerificationTests(APIAssertions, TestCase):
    def setUp(self):
        EntregaMemoria.clear()
        self.clock = Clock()
        clock_patch = patch('apps.accounts.services.now', self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def verify(self, user, channel='PHONE', value=None):
        client = self.client_for(user)
        if channel == 'PHONE':
            response = client.post(PHONE_URL, {'telefono': value or user.phone}, format='json')
        else:
            response = client.post(EMAIL_URL, {'email': value or user.email}, format='json')
        self.assertEqual(response.status_code, 202, response.content)
        challenge_id = response.json()['data']['challenge_id']
        return client.post(confirm_url(challenge_id), {'code': EntregaMemoria.last_code()}, format='json')

    def test_confirmation_marks_contact_date_and_version(self):
        user = make_user()
        self.clock.advance(minutes=3)
        response = self.verify(user)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        data = response.json()['data']
        self.assertEqual(set(data), {'challenge_id', 'status', 'channel', 'verified_at'})
        self.assertEqual((data['status'], data['channel'], data['verified_at']), ('VERIFIED', 'PHONE', '2026-11-20T18:03:00Z'))
        user.refresh_from_db()
        self.assertTrue(user.phone_verified)
        self.assertEqual(user.phone_verified_at, T0 + timedelta(minutes=3))
        self.assertFalse(user.email_verified)
        self.assertEqual(user.version, 2)
        audit = Auditoria.objects.get(resource_id=user.public_id, action='PHONE_VERIFIED')
        self.assertEqual((audit.actor_id, audit.before_version, audit.after_version), (user.pk, 1, 2))

        self.clock.advance(minutes=1)
        self.assertEqual(self.verify(user, 'EMAIL').status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.email_verified)
        self.assertEqual(user.version, 3)

    def test_contact_verified_in_another_account_is_kept_by_that_account(self):
        verified_since = T0 - timedelta(days=400)
        owner_a = make_user(nombre='Dueña anterior', email='anterior@ejemplo.mx')
        User.objects.filter(pk=owner_a.pk).update(phone_verified=True, phone_verified_at=verified_since)
        owner_a.refresh_from_db()
        updated_at_a = owner_a.updated_at
        ranch = Ranch.objects.create(
            name='Rancho QA anterior', country='México', state='Jalisco', municipality='Municipio QA',
            locality='Localidad QA', descriptive_location='Instalación ficticia', official_owner=owner_a,
            created_by=owner_a, updated_by=owner_a,
        )
        link = Vinculo.objects.create(
            user=owner_a, scope_type='RANCH', ranch=ranch, profile='OWNER', permissions=['animals.view'],
            valid_from=T0 - timedelta(days=400), created_by=owner_a, updated_by=owner_a,
        )

        registration = APIClient().post(REGISTER_URL, payload(nombre='Nueva titular', email='nueva@ejemplo.mx'), format='json')
        self.assertEqual(registration.status_code, 201)
        new_b = User.objects.get(public_id=registration.json()['data']['id'])
        self.assertNotEqual(new_b.pk, owner_a.pk)

        self.clock.advance(minutes=1)
        client = self.client_for(new_b)
        requested = client.post(PHONE_URL, {'telefono': PHONE}, format='json')
        # Pedir el código responde igual exista o no otra cuenta con ese contacto.
        self.assertEqual(requested.status_code, 202, requested.content)
        self.assertEqual(set(requested.json()['data']), {'challenge_id', 'status', 'expires_at'})
        challenge_id = requested.json()['data']['challenge_id']
        code = EntregaMemoria.last_code()

        response = client.post(confirm_url(challenge_id), {'code': code}, format='json')
        # Respuesta pública: conflicto genérico, sin detalles ni datos de la otra cuenta.
        self.assertEqual(self.assert_api_error(response, 409, 'STATE_CONFLICT')['details'], [])
        self.assertEqual(response['Cache-Control'], 'no-store')
        for leaked in (str(owner_a.public_id), 'Dueña anterior', 'anterior@ejemplo.mx', str(ranch.pk), 'Rancho QA', PHONE):
            self.assertNotContains(response, leaked, status_code=409)

        # A conserva la cuenta y el medio, sin ningún cambio ni rastro propio.
        owner_a.refresh_from_db()
        self.assertTrue(owner_a.phone_verified)
        self.assertEqual(owner_a.phone_verified_at, verified_since)
        self.assertEqual(owner_a.phone, PHONE)
        self.assertEqual(owner_a.version, 1)
        self.assertEqual(owner_a.updated_at, updated_at_a)
        self.assertEqual(owner_a.status, 'ACTIVE')
        self.assertFalse(Auditoria.objects.filter(resource_id=owner_a.public_id).exists())
        link.refresh_from_db()
        ranch.refresh_from_db()
        self.assertEqual((link.user_id, link.status), (owner_a.pk, 'ACTIVE'))
        self.assertEqual(ranch.official_owner_id, owner_a.pk)

        # B sigue sin verificar y sin nada de A; su intento queda en su propio rastro.
        new_b.refresh_from_db()
        self.assertFalse(new_b.phone_verified)
        self.assertIsNone(new_b.phone_verified_at)
        self.assertEqual(new_b.version, 1)
        self.assertEqual(new_b.nombre, 'Nueva titular')
        self.assertFalse(Vinculo.objects.filter(user=new_b).exists())
        self.assertFalse(Ranch.objects.filter(official_owner=new_b).exists())
        self.assertFalse(Auditoria.objects.filter(action__in=('PHONE_VERIFIED', 'PHONE_VERIFICATION_REVOKED')).exists())
        audit = Auditoria.objects.get(action='PHONE_VERIFICATION_WITHHELD')
        self.assertEqual((audit.resource_id, audit.actor_type, audit.actor_id), (new_b.public_id, 'USER', new_b.pk))
        self.assertEqual((audit.before_version, audit.after_version), (None, None))

        # El código correcto se gastó: repetirlo ya es el rechazo genérico.
        challenge = DesafioVerificacion.objects.get(pk=challenge_id)
        self.assertEqual((challenge.status, challenge.verified_at, challenge.attempts), ('WITHHELD', None, 0))
        again = client.post(confirm_url(challenge_id), {'code': code}, format='json')
        self.assert_api_error(again, 400, 'VALIDATION_ERROR')
        self.assertEqual(Auditoria.objects.filter(action='PHONE_VERIFICATION_WITHHELD').count(), 1)

    def test_wrong_code_answers_the_same_with_or_without_another_holder(self):
        holder = make_user(email='titular@ejemplo.mx', phone_verified=True)
        with_holder = make_user(email='con-titular@ejemplo.mx')
        without_holder = make_user(phone=OTHER_PHONE, email='sin-titular@ejemplo.mx')
        bodies = []
        for user in (with_holder, without_holder):
            challenge = make_challenge(user, created=self.clock())
            response = self.client_for(user).post(confirm_url(challenge.id), {'code': '654321'}, format='json')
            error = self.assert_api_error(response, 400, 'VALIDATION_ERROR')
            bodies.append((error['message'], error['details']))
            challenge.refresh_from_db()
            self.assertEqual((challenge.status, challenge.attempts), ('PENDING', 1))
        self.assertEqual(bodies[0], bodies[1])
        holder.refresh_from_db()
        self.assertTrue(holder.phone_verified)
        self.assertFalse(Auditoria.objects.filter(action='PHONE_VERIFICATION_WITHHELD').exists())

    def test_email_verified_in_another_account_is_compared_without_case(self):
        owner_a = make_user(phone=OTHER_PHONE, email='Compartido@ejemplo.mx')
        User.objects.filter(pk=owner_a.pk).update(email_verified=True, email_verified_at=T0)
        new_b = make_user(email='compartido@ejemplo.mx')
        self.assert_api_error(self.verify(new_b, 'EMAIL'), 409, 'STATE_CONFLICT')
        owner_a.refresh_from_db()
        new_b.refresh_from_db()
        self.assertFalse(new_b.email_verified)
        self.assertTrue(owner_a.email_verified)
        self.assertEqual(owner_a.email_verified_at, T0)
        self.assertEqual(owner_a.version, 1)

    def test_contact_can_be_verified_once_the_other_account_no_longer_holds_it(self):
        # Sin procedimiento de reasignación todavía: aquí solo se comprueba que la
        # retención depende del estado vigente y no deja a la cuenta bloqueada.
        owner_a = make_user(email='anterior@ejemplo.mx', phone_verified=True)
        new_b = make_user(email='nueva@ejemplo.mx')
        self.assert_api_error(self.verify(new_b), 409, 'STATE_CONFLICT')
        User.objects.filter(pk=owner_a.pk).update(phone_verified=False, phone_verified_at=None)
        self.clock.advance(minutes=2)
        self.assertEqual(self.verify(new_b).status_code, 200)
        new_b.refresh_from_db()
        self.assertTrue(new_b.phone_verified)


class ConstraintTests(TestCase):
    def test_verified_phone_is_unique(self):
        make_user(phone_verified=True)
        make_user(email='otra@ejemplo.mx')  # declarado sin verificar: permitido
        with self.assertRaises(IntegrityError) as raised, transaction.atomic():
            make_user(email='tercera@ejemplo.mx', phone_verified=True)
        self.assertEqual(raised.exception.__cause__.diag.constraint_name, 'uniq_verified_phone')

    def test_verified_email_is_unique_without_case(self):
        make_user(email='Unica@ejemplo.mx', email_verified=True)
        make_user(phone=OTHER_PHONE, email='unica@ejemplo.mx')
        with self.assertRaises(IntegrityError) as raised, transaction.atomic():
            User.objects.filter(email='unica@ejemplo.mx').update(email_verified=True)
        self.assertEqual(raised.exception.__cause__.diag.constraint_name, 'uniq_verified_email')

    def test_verified_flag_requires_a_contact(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user(phone=None, phone_verified=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user(email='', email_verified=True)

    def test_one_pending_challenge_per_account_and_channel(self):
        user = make_user()
        fields = dict(user=user, channel='PHONE', destination_hash='c' * 64, code_hash='a' * 64, origin_hash='b' * 64,
                      created_at=T0, expires_at=T0 + timedelta(minutes=10))
        DesafioVerificacion.objects.create(**fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            DesafioVerificacion.objects.create(**fields)

    def test_users_created_without_username_get_an_opaque_one(self):
        user = make_user()
        self.assertTrue(user.username.startswith('u_'))
        self.assertEqual(len(user.username), 34)
        self.assertNotEqual(make_user(email='dos@ejemplo.mx').username, user.username)


class PublicIdMigrationTests(TransactionTestCase):
    """Las cuentas existentes reciben un public_id distinto al migrar."""

    def test_existing_accounts_get_distinct_public_ids(self):
        from django.db.migrations.executor import MigrationExecutor

        before = [('accounts', '0002_user_closed_at_user_email_verified_and_more')]
        after = [('accounts', '0005_public_id_unico')]
        executor = MigrationExecutor(connection)
        executor.migrate(before)
        try:
            OldUser = executor.loader.project_state(before).apps.get_model('accounts', 'User')
            for index in range(3):
                OldUser.objects.create(username=f'existente-{index}', password='!', phone=f'+52331234567{index}')
            executor = MigrationExecutor(connection)
            executor.loader.build_graph()
            executor.migrate(after)
            NewUser = executor.loader.project_state(after).apps.get_model('accounts', 'User')
            public_ids = list(NewUser.objects.values_list('public_id', flat=True))
            self.assertEqual(len(public_ids), 3)
            self.assertNotIn(None, public_ids)
            self.assertEqual(len(set(public_ids)), 3)
            self.assertEqual(set(NewUser.objects.values_list('version', flat=True)), {1})
        finally:
            executor = MigrationExecutor(connection)
            executor.loader.build_graph()
            executor.migrate(executor.loader.graph.leaf_nodes())


@override_settings(VERIFICATION_DELIVERY_BACKEND=MEMORY)
class ConcurrencyTests(TransactionTestCase):
    """Peticiones simultáneas reales: cada hilo usa su propia conexión."""

    def setUp(self):
        EntregaMemoria.clear()
        self.assertEqual(connection.vendor, 'postgresql')

    def run_parallel(self, calls):
        barrier = Barrier(len(calls), timeout=20)

        def worker(call):
            try:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    pid = cursor.fetchone()[0]
                barrier.wait()
                return pid, call()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(calls)) as executor:
            futures = [executor.submit(worker, call) for call in calls]
            outcomes = [future.result(timeout=60) for future in futures]
        self.assertEqual(len({pid for pid, _ in outcomes}), len(calls))
        return [response for _, response in outcomes]

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def challenge_for(self, user):
        challenge = services.request_challenge(
            user=user, channel='PHONE', value=user.phone, origin_hash=services.origin_fingerprint('192.0.2.1'),
        )
        return challenge.id, EntregaMemoria.last_code()

    def test_simultaneous_correct_confirmations_have_one_winner(self):
        user = make_user()
        challenge_id, code = self.challenge_for(user)
        responses = self.run_parallel([
            (lambda: self.client_for(user).post(confirm_url(challenge_id), {'code': code}, format='json'))
            for _ in range(4)
        ])
        self.assertEqual(sorted(r.status_code for r in responses), [200, 400, 400, 400])
        user.refresh_from_db()
        self.assertEqual((user.phone_verified, user.version), (True, 2))
        self.assertEqual(Auditoria.objects.filter(action='PHONE_VERIFIED').count(), 1)

    def test_simultaneous_requests_do_not_exceed_limits(self):
        users = [make_user(phone=phone_number(index), email=f'concurrente{index}@ejemplo.mx') for index in range(8)]
        responses = self.run_parallel([
            (lambda user=user: self.client_for(user).post(
                PHONE_URL, {'telefono': user.phone}, format='json', REMOTE_ADDR='203.0.113.99',
            ))
            for user in users
        ])
        self.assertEqual(sorted(r.status_code for r in responses), [202] * 5 + [429] * 3)
        self.assertEqual(DesafioVerificacion.objects.count(), 5)

        single = make_user(email='una@ejemplo.mx')
        responses = self.run_parallel([
            (lambda: self.client_for(single).post(PHONE_URL, {'telefono': PHONE}, format='json', REMOTE_ADDR=f'198.51.100.{index}'))
            for index in range(4)
        ])
        self.assertEqual(sorted(r.status_code for r in responses), [202, 429, 429, 429])
        self.assertEqual(DesafioVerificacion.objects.filter(user=single).count(), 1)

    def test_simultaneous_failures_never_exceed_five_attempts(self):
        user = make_user()
        challenge_id, code = self.challenge_for(user)
        wrong = '000000' if code != '000000' else '111111'
        responses = self.run_parallel([
            (lambda: self.client_for(user).post(confirm_url(challenge_id), {'code': wrong}, format='json'))
            for _ in range(10)
        ])
        self.assertEqual([r.status_code for r in responses], [400] * 10)
        challenge = DesafioVerificacion.objects.get(pk=challenge_id)
        self.assertEqual((challenge.attempts, challenge.status), (5, 'LOCKED'))
        response = self.client_for(user).post(confirm_url(challenge_id), {'code': code}, format='json')
        self.assertEqual(response.status_code, 400)
        user.refresh_from_db()
        self.assertFalse(user.phone_verified)

    def test_simultaneous_registrations_respect_origin_limit(self):
        with override_settings(PRIVACY_NOTICE_VERSION=NOTICE, REGISTRATION_RATE_LIMIT_PER_HOUR=3):
            responses = self.run_parallel([
                (lambda index=index: APIClient().post(
                    REGISTER_URL, payload(email=f'alta{index}@ejemplo.mx'), format='json', REMOTE_ADDR='203.0.113.120',
                ))
                for index in range(6)
            ])
        self.assertEqual(sorted(r.status_code for r in responses), [201] * 3 + [429] * 3)
        self.assertEqual(User.objects.count(), 3)

    def test_simultaneous_requests_to_one_destination_from_many_accounts_and_origins(self):
        users = [make_user(email=f'destino{index}@ejemplo.mx') for index in range(12)]
        responses = self.run_parallel([
            (lambda index=index, user=user: self.client_for(user).post(
                PHONE_URL, {'telefono': PHONE}, format='json', REMOTE_ADDR=f'2001:db8:{index + 1:x}::1',
            ))
            for index, user in enumerate(users)
        ])
        self.assertEqual(sorted(r.status_code for r in responses), [202] + [429] * 11)
        self.assertEqual(len(EntregaMemoria.outbox), 1)

    def test_many_accounts_confirming_the_same_contact_leave_the_first_holder(self):
        users = [make_user(email=f'titular{index}@ejemplo.mx') for index in range(4)]
        challenges = [make_challenge(user) for user in users]
        with capture_logs() as records:
            responses = self.run_parallel([
                (lambda user=user, challenge=challenge: self.client_for(user).post(
                    confirm_url(challenge.id), {'code': '123456'}, format='json',
                ))
                for user, challenge in zip(users, challenges)
            ])
        # La primera queda verificada y nadie se la quita; las demás gastan su código.
        self.assertEqual(sorted(r.status_code for r in responses), [200] + [409] * 3)
        winner = users[[r.status_code for r in responses].index(200)]
        self.assertEqual(
            list(User.objects.filter(phone=PHONE, phone_verified=True).values_list('pk', 'version')), [(winner.pk, 2)],
        )
        self.assertEqual(User.objects.filter(phone=PHONE, version=1).count(), 3)
        self.assertEqual(Auditoria.objects.filter(action='PHONE_VERIFIED').count(), 1)
        self.assertEqual(Auditoria.objects.filter(action='PHONE_VERIFICATION_WITHHELD').count(), 3)
        self.assertFalse(Auditoria.objects.filter(action='PHONE_VERIFICATION_REVOKED').exists())
        self.assertEqual(
            sorted(DesafioVerificacion.objects.values_list('status', flat=True)), ['VERIFIED'] + ['WITHHELD'] * 3,
        )
        output = '\n'.join(records)
        self.assertNotIn(PHONE, output)
        # Ninguna llegó a chocar con la restricción: el bloqueo del destino las ordenó.
        self.assertNotIn('uniq_verified_phone', output)

    def test_cross_confirmations_keep_each_holder(self):
        for round_number in range(3):
            with self.subTest(round=round_number):
                user_a = make_user(phone=phone_number(2 * round_number), email=f'cruce-a{round_number}@ejemplo.mx')
                user_b = make_user(phone=phone_number(2 * round_number + 1), email=f'cruce-b{round_number}@ejemplo.mx')
                # A tiene verificado su teléfono y B su correo; cada uno declara el contacto del otro.
                User.objects.filter(pk=user_a.pk).update(phone_verified=True, email=user_b.email)
                User.objects.filter(pk=user_b.pk).update(email_verified=True, phone=user_a.phone)
                user_a.refresh_from_db()
                user_b.refresh_from_db()
                challenge_a = make_challenge(user_a, channel='EMAIL')
                challenge_b = make_challenge(user_b, channel='PHONE')
                responses = self.run_parallel([
                    lambda: self.client_for(user_a).post(confirm_url(challenge_a.id), {'code': '123456'}, format='json'),
                    lambda: self.client_for(user_b).post(confirm_url(challenge_b.id), {'code': '123456'}, format='json'),
                ])
                # Cada una pide el contacto que la otra conserva: ninguna lo obtiene
                # y ninguna espera a la otra (ya no se bloquean filas ajenas).
                self.assertEqual([r.status_code for r in responses], [409, 409])
                user_a.refresh_from_db()
                user_b.refresh_from_db()
                self.assertEqual((user_a.phone_verified, user_a.email_verified), (True, False))
                self.assertEqual((user_b.phone_verified, user_b.email_verified), (False, True))


@override_settings(VERIFICATION_DELIVERY_BACKEND=MEMORY)
class DestinationLimitTests(APIAssertions, TestCase):
    """Límite por destino compartido por todas las cuentas y orígenes."""

    def setUp(self):
        EntregaMemoria.clear()
        self.clock = Clock()
        clock_patch = patch('apps.accounts.services.now', self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.users = [make_user(email=f'victima{index}@ejemplo.mx') for index in range(12)]

    def request(self, index, value=PHONE):
        client = APIClient()
        client.force_authenticate(self.users[index])
        return client.post(PHONE_URL, {'telefono': value}, format='json', REMOTE_ADDR=f'2001:db8:{index + 1:x}::1')

    def test_interval_hour_and_day_limits_per_destination(self):
        # Doce cuentas, doce redes IPv6 /64, el mismo minuto: un solo envío.
        statuses = [self.request(index).status_code for index in range(12)]
        self.assertEqual(statuses, [202] + [429] * 11)
        for index in range(1, 5):
            self.clock.advance(seconds=60)
            self.assertEqual(self.request(index).status_code, 202)
        self.clock.advance(seconds=60)
        response = self.request(5)
        self.assert_api_error(response, 429, 'RATE_LIMITED')
        self.assertEqual(response['Retry-After'], str(3600 - 300))

        self.clock.set(T0 + timedelta(hours=1))
        for index in range(5, 10):
            self.assertEqual(self.request(index).status_code, 202)
            self.clock.advance(seconds=60)
        self.clock.set(T0 + timedelta(hours=2, minutes=10))
        response = self.request(10)
        self.assert_api_error(response, 429, 'RATE_LIMITED')
        self.assertEqual(response['Retry-After'], str(int(timedelta(hours=21, minutes=50).total_seconds())))
        # Diez desafíos al día, cinco intentos cada uno: como máximo 50 intentos contra el destino.
        destination = services.destination_fingerprint('PHONE', PHONE)
        self.assertEqual(DesafioVerificacion.objects.filter(destination_hash=destination).count(), 10)
        self.assertEqual(len(EntregaMemoria.outbox), 10)
        # Es temporal: al día siguiente el dueño legítimo puede pedir su código.
        self.clock.set(T0 + timedelta(days=1, minutes=1))
        self.assertEqual(self.request(11).status_code, 202)

    def test_destination_rejection_is_indistinguishable_from_other_limits(self):
        self.assertEqual(self.request(0).status_code, 202)
        by_destination = self.request(1)
        self.clock.advance(seconds=30)
        by_account = self.request(0)
        first = self.assert_api_error(by_destination, 429, 'RATE_LIMITED')
        second = self.assert_api_error(by_account, 429, 'RATE_LIMITED')
        self.assertEqual(first, second)
        self.assertEqual(set(by_destination.json()), set(by_account.json()))

    def test_destination_limits_are_configurable(self):
        with override_settings(VERIFICATION_DESTINATION_SENDS_PER_HOUR=2, VERIFICATION_DESTINATION_RESEND_SECONDS=120):
            self.assertEqual(self.request(0).status_code, 202)
            self.clock.advance(seconds=60)
            response = self.request(1)
            self.assert_api_error(response, 429, 'RATE_LIMITED')
            self.assertEqual(response['Retry-After'], '60')
            self.clock.advance(seconds=60)
            self.assertEqual(self.request(1).status_code, 202)
            self.clock.advance(seconds=120)
            self.assert_api_error(self.request(2), 429, 'RATE_LIMITED')

    def test_email_destination_is_compared_in_canonical_form(self):
        first = make_user(phone=phone_number(1), email='Correo@ejemplo.mx')
        second = make_user(phone=phone_number(2), email='correo@ejemplo.mx')
        for index, user in enumerate((first, second)):
            client = APIClient()
            client.force_authenticate(user)
            response = client.post(EMAIL_URL, {'email': user.email}, format='json', REMOTE_ADDR=f'192.0.2.{index + 1}')
            self.assertEqual(response.status_code, 202 if index == 0 else 429)
        self.assertEqual(
            services.destination_fingerprint('EMAIL', 'CORREO@ejemplo.mx'),
            services.destination_fingerprint('EMAIL', 'correo@ejemplo.mx'),
        )


class OriginTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def key(self, remote, forwarded=None):
        extra = {'REMOTE_ADDR': remote}
        if forwarded is not None:
            extra['HTTP_X_FORWARDED_FOR'] = forwarded
        return origin_key(self.factory.post('/api/v1/auth/register/', **extra))

    def test_ipv6_is_grouped_by_64_and_ipv4_is_complete(self):
        self.assertEqual(self.key('2001:db8:1:2::1'), self.key('2001:db8:1:2:ffff:ffff:ffff:ffff'))
        self.assertEqual(self.key('2001:db8:1:2::1'), '2001:db8:1:2::/64')
        self.assertNotEqual(self.key('2001:db8:1:2::1'), self.key('2001:db8:1:3::1'))
        self.assertEqual(self.key('203.0.113.7'), '203.0.113.7')
        self.assertNotEqual(self.key('203.0.113.7'), self.key('203.0.113.8'))
        self.assertEqual(self.key('::ffff:203.0.113.7'), '203.0.113.7')

    def test_forwarded_header_is_ignored_without_trusted_proxies(self):
        with override_settings(TRUSTED_PROXY_COUNT=0):
            self.assertEqual(self.key('10.0.0.1', '198.51.100.9'), '10.0.0.1')

    def test_trusted_proxies_count_from_the_right(self):
        with override_settings(TRUSTED_PROXY_COUNT=1):
            # El cliente puede escribir entradas a la izquierda; solo cuenta la del proxy.
            self.assertEqual(self.key('10.0.0.1', '1.2.3.4, 198.51.100.9'), '198.51.100.9')
            self.assertEqual(self.key('10.0.0.1', '2001:db8:5:6::9'), '2001:db8:5:6::/64')
        with override_settings(TRUSTED_PROXY_COUNT=2):
            self.assertEqual(self.key('10.0.0.1', '1.2.3.4, 198.51.100.9, 10.0.0.2'), '198.51.100.9')

    def test_missing_short_or_malformed_header_falls_back_to_remote_addr(self):
        with override_settings(TRUSTED_PROXY_COUNT=2):
            for forwarded in (None, '', '198.51.100.9', 'no-es-ip, 10.0.0.2', '198.51.100.9, basura', ',,'):
                with self.subTest(forwarded=forwarded):
                    self.assertEqual(self.key('10.0.0.1', forwarded), '10.0.0.1')

    @override_settings(PRIVACY_NOTICE_VERSION=NOTICE, REGISTRATION_RATE_LIMIT_PER_HOUR=1)
    def test_registration_limit_groups_ipv6_by_64(self):
        client = APIClient()
        self.assertEqual(client.post(REGISTER_URL, payload(), format='json', REMOTE_ADDR='2001:db8:9:9::1').status_code, 201)
        response = client.post(REGISTER_URL, payload(), format='json', REMOTE_ADDR='2001:db8:9:9::abcd')
        self.assertEqual(response.status_code, 429)
        self.assertEqual(client.post(REGISTER_URL, payload(), format='json', REMOTE_ADDR='2001:db8:9:a::1').status_code, 201)


class EntregaRota(EntregaCodigo):
    """Proveedor que falla con un mensaje que incluye datos sensibles."""

    last_code = None

    def available(self):
        return True

    def send(self, *, channel, destination, code):
        EntregaRota.last_code = code
        raise RuntimeError(f'fallo al enviar {code} a {destination}')


@override_settings(PRIVACY_NOTICE_VERSION=NOTICE, VERIFICATION_DELIVERY_BACKEND=MEMORY)
class HardeningTests(APIAssertions, TestCase):
    """Correcciones de la revisión de seguridad de API-005."""

    def setUp(self):
        EntregaMemoria.clear()
        self.user = make_user()
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def raw(self, url, body, client=None):
        return (client or self.client).post(url, body, content_type='application/json')

    def test_deeply_nested_json_is_invalid_request(self):
        body = '{"a":' * 5000 + '1' + '}' * 5000
        challenge = make_challenge(self.user)
        for url, client in ((REGISTER_URL, APIClient()), (PHONE_URL, None), (EMAIL_URL, None), (confirm_url(challenge.id), None)):
            with self.subTest(url=url):
                response = self.raw(url, body, client)
                self.assertEqual(self.assert_api_error(response, 400, 'INVALID_REQUEST')['details'], [])
                self.assertEqual(response['Cache-Control'], 'no-store')

    def test_nesting_limit_does_not_depend_on_python_version(self):
        # Python 3.12 interpreta 5000 niveles sin RecursionError (3.13 no): el límite debe
        # ser explícito. 100 niveles se interpretan en cualquier versión de Python.
        from .parsers import MAX_JSON_DEPTH

        challenge = make_challenge(self.user)
        too_deep = '{"a":' * 100 + '1' + '}' * 100
        for url, client in ((REGISTER_URL, APIClient()), (PHONE_URL, None), (EMAIL_URL, None), (confirm_url(challenge.id), None)):
            with self.subTest(url=url):
                self.assert_api_error(self.raw(url, too_deep, client), 400, 'INVALID_REQUEST')
        for depth, code in ((MAX_JSON_DEPTH, 'VALIDATION_ERROR'), (MAX_JSON_DEPTH + 1, 'INVALID_REQUEST')):
            with self.subTest(depth=depth):
                body = '{"telefono":' + '[' * (depth - 1) + ']' * (depth - 1) + '}'
                self.assert_api_error(self.raw(PHONE_URL, body), 400, code)
        challenge.refresh_from_db()
        self.assertEqual(challenge.attempts, 0)

    def test_non_object_surrogate_and_null_bodies_never_500(self):
        cases = [
            (REGISTER_URL, '[]'), (REGISTER_URL, '"texto"'), (REGISTER_URL, '1'), (REGISTER_URL, 'null'),
            (REGISTER_URL, '{"nombre": "\\ud800", "telefono": "+523312345678"}'),
            (REGISTER_URL, '{"\\udfff": 1}'),
            (PHONE_URL, '{"telefono": "\\ud83d"}'),
            (PHONE_URL, '{"telefono": "+523312345678\\u0000"}'),
            (EMAIL_URL, '{"email": "ana\\u0000@ejemplo.mx"}'),
            (EMAIL_URL, '{"email": "\\udc00@ejemplo.mx"}'),
            (EMAIL_URL, '[]'),
            (PHONE_URL, 'null'),
        ]
        for url, body in cases:
            with self.subTest(url=url, body=body):
                client = APIClient() if url == REGISTER_URL else None
                response = self.raw(url, body, client)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn(response.json()['error']['code'], {'INVALID_REQUEST', 'VALIDATION_ERROR'})
        for changes in ({'nombre': 'Ana\x00QA'}, {'password': 'frase de prueba\x00 larga'}):
            with self.subTest(changes=changes):
                self.assertEqual(APIClient().post(REGISTER_URL, payload(**changes), format='json').status_code, 400)
        self.assertEqual(User.objects.count(), 1)

    def test_code_format_variants_do_not_consume_attempts(self):
        challenge = make_challenge(self.user, code='012345')
        for code in (
            '０１２３４５', '0012345', '12345', '01 2345',
            '٠١٢٣٤٥', '012345a', '+12345',
        ):
            with self.subTest(code=code):
                error = self.assert_api_error(
                    self.client.post(confirm_url(challenge.id), {'code': code}, format='json'), 400, 'VALIDATION_ERROR',
                )
                self.assertEqual(error['details'][0]['code'], 'INVALID_FORMAT')
        challenge.refresh_from_db()
        self.assertEqual(challenge.attempts, 0)
        # Los espacios de los extremos se recortan; los ceros a la izquierda se conservan.
        response = self.client.post(confirm_url(challenge.id), {'code': ' 012345\n'}, format='json')
        self.assertEqual(response.status_code, 200)

    def test_confirm_accepts_any_valid_uuid_representation(self):
        challenge = make_challenge(self.user)
        response = self.client.post(confirm_url(str(challenge.id).upper()), {'code': '123456'}, format='json')
        self.assertEqual(response.status_code, 200)
        for bad in ('no-es-uuid', '1234', str(challenge.id)[:-1] + 'g'):
            with self.subTest(bad=bad):
                response = self.client.post(confirm_url(bad), {'code': '123456'}, format='json')
                self.assertEqual(self.assert_api_error(response, 404, 'NOT_FOUND')['details'], [])
                self.assertEqual(response['Cache-Control'], 'no-store')

    def test_no_store_on_route_404_middleware_400_and_500(self):
        response = self.client.post('/api/v1/auth/no-existe/', {}, format='json')
        self.assert_api_error(response, 404, 'NOT_FOUND')
        self.assertEqual(response['Cache-Control'], 'no-store')

        with self.assertLogs('django.security.DisallowedHost', 'ERROR'):
            response = APIClient().post(REGISTER_URL, payload(), format='json', HTTP_HOST='intruso.example')
        self.assert_api_error(response, 400, 'INVALID_REQUEST')
        self.assertEqual(response['Cache-Control'], 'no-store')

        with patch('apps.accounts.views.services.register_account', side_effect=RuntimeError('privado')), \
                self.assertLogs('apps.core.exceptions', 'ERROR'):
            response = Client(raise_request_exception=False).post(
                REGISTER_URL, payload(), content_type='application/json',
            )
        self.assert_api_error(response, 500, 'INTERNAL_ERROR')
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertNotIn('Cache-Control', self.client.get('/api/v1/health/'))

    def test_development_notice_version_is_refused_without_debug(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'PRIVACY_NOTICE_VERSION'):
            check_privacy_notice_version('dev-provisional-0', debug=False)
        self.assertEqual(check_privacy_notice_version('dev-provisional-0', debug=True), 'dev-provisional-0')
        self.assertEqual(check_privacy_notice_version('aviso-2026-12', debug=False), 'aviso-2026-12')
        self.assertEqual(check_privacy_notice_version('', debug=False), '')

    @override_settings(VERIFICATION_DELIVERY_BACKEND='apps.accounts.tests.EntregaRota')
    def test_unexpected_delivery_failure_is_503_and_logs_only_the_type(self):
        with capture_logs() as records:
            response = self.client.post(PHONE_URL, {'telefono': PHONE}, format='json')
        self.assertEqual(self.assert_api_error(response, 503, 'SERVICE_UNAVAILABLE')['details'], [])
        self.assertEqual(DesafioVerificacion.objects.count(), 0)
        output = '\n'.join(records)
        self.assertIn('RuntimeError', output)
        self.assertNotIn(PHONE, output)
        self.assertIsNotNone(EntregaRota.last_code)
        self.assertNotIn(EntregaRota.last_code, output)
        self.assertNotIn('Traceback', output)

    def test_uniqueness_violation_on_confirm_is_controlled_and_does_not_log_contact(self):
        holder = make_user(phone=OTHER_PHONE, email='dup@ejemplo.mx')
        User.objects.filter(pk=holder.pk).update(email_verified=True)
        User.objects.filter(pk=self.user.pk).update(email='dup@ejemplo.mx')
        self.user.refresh_from_db()
        challenge = make_challenge(self.user, channel='EMAIL')
        # Se simula una búsqueda de titulares desalineada con la restricción.
        with patch('apps.accounts.services._verified_holders', return_value=User.objects.none()), \
                capture_logs() as records:
            response = self.client.post(confirm_url(challenge.id), {'code': '123456'}, format='json')
        self.assertEqual(self.assert_api_error(response, 409, 'STATE_CONFLICT')['details'], [])
        output = '\n'.join(records)
        self.assertIn('uniq_verified_email', output)
        self.assertNotIn('dup@', output)
        self.assertNotIn('dup@', response.content.decode())
        holder.refresh_from_db()
        self.user.refresh_from_db()
        challenge.refresh_from_db()
        self.assertTrue(holder.email_verified)
        self.assertFalse(self.user.email_verified)
        self.assertEqual(challenge.status, 'PENDING')

    def test_verification_flow_does_not_log_or_store_contacts_codes_or_ip(self):
        ip = '198.51.100.77'
        with capture_logs() as records:
            response = self.client.post(PHONE_URL, {'telefono': PHONE}, format='json', REMOTE_ADDR=ip)
            self.assertEqual(response.status_code, 202)
            code = EntregaMemoria.last_code()
            challenge_id = response.json()['data']['challenge_id']
            wrong = '999999' if code != '999999' else '888888'
            self.client.post(confirm_url(challenge_id), {'code': wrong}, format='json')
            self.assertEqual(self.client.post(confirm_url(challenge_id), {'code': code}, format='json').status_code, 200)
        output = '\n'.join(records)
        audit = repr(list(Auditoria.objects.values()))
        for secret in (ip, PHONE, PHONE[1:], 'ana.qa@ejemplo.mx', PASSWORD, code):
            self.assertNotIn(secret, output)
            self.assertNotIn(secret, audit)

    def test_canonical_email_forms_agree_between_python_and_database(self):
        holder = make_user(phone=OTHER_PHONE, email='Mixto@Ejemplo.mx')
        User.objects.filter(pk=holder.pk).update(email_verified=True)
        found = services._verified_holders('EMAIL', 'mixto@ejemplo.MX')
        self.assertEqual(list(found.values_list('pk', flat=True)), [holder.pk])
