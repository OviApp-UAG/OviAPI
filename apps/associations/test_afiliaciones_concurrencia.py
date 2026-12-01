"""Concurrencia de API-013 con hilos reales sobre PostgreSQL (como las de API-004/005).

Cada hilo abre su propia conexión; una barrera los libera a la vez. Se comprueba el resultado
en la base: una sola afiliación activa, una sola transición a ENDED, un solo evento y un solo
expediente congelado, sin estados a medias.
"""

import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import mock

from django.db import close_old_connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.models import User
from apps.auditing.models import Auditoria
from apps.ranches.models import Ranch, Vinculo
from apps.synchronization.models import Operacion

from . import services as A
from .models import Afiliacion, ArchivoAfiliacion, Association, Solicitud

TERMINOS = '1.0'
MOTIVO = 'Motivo suficiente para la decisión concurrente'


def techo(perfil):
    """Permisos concedidos en el vínculo: todo el techo del perfil en el catálogo de API-009."""
    return sorted(p.value for p in PROFILE_CATALOG['1.0'][perfil].max_permissions)


def en_paralelo(tareas):
    barrera = Barrier(len(tareas), timeout=20)

    def correr(tarea):
        close_old_connections()
        try:
            barrera.wait()
            return tarea()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=len(tareas)) as grupo:
        return list(grupo.map(correr, tareas))


@override_settings(AFFILIATION_TERMS_VERSION=TERMINOS, AFFILIATION_NON_WORKING_DAYS=())
class ConcurrenciaAfiliacionTests(TransactionTestCase):
    def setUp(self):
        desde = timezone.now() - timedelta(days=30)
        self.dueno = User.objects.create_user(username='qa-conc-dueno', nombre='Dueña concurrente')
        self.admins = [User.objects.create_user(username=f'qa-conc-admin-{i}', nombre=f'Admin {i}') for i in (1, 2)]
        self.rancho = Ranch.objects.create(
            name='Rancho concurrente', country='México', state='Jalisco', municipality='Municipio QA',
            locality='Localidad QA', descriptive_location='Instalación ficticia', official_owner=self.dueno,
            created_by=self.dueno,
        )
        self.asociaciones = [Association.objects.create(name=f'Asociación concurrente {i}') for i in (1, 2)]
        Vinculo.objects.create(user=self.dueno, scope_type='RANCH', ranch=self.rancho, profile='OWNER',
                               permissions=techo('OWNER'), valid_from=desde)
        for admin, asociacion in zip(self.admins, self.asociaciones):
            Vinculo.objects.create(user=admin, scope_type='ASSOCIATION', association=asociacion,
                                   profile='ASSOCIATION_ADMIN', permissions=techo('ASSOCIATION_ADMIN'),
                                   valid_from=desde)

    def post(self, usuario, url, cuerpo):
        cliente = APIClient()
        cliente.force_authenticate(usuario)
        return cliente.post(url, cuerpo, format='json')

    def solicitar(self, asociacion):
        respuesta = self.post(self.dueno, f'/api/v1/ranches/{self.rancho.pk}/affiliations/', {
            'operation_id': str(uuid.uuid4()), 'association_id': str(asociacion.pk), 'shared_sections': [],
            'terms_version': TERMINOS, 'terms_accepted': True,
        })
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        return respuesta.json()['data']

    def url_solicitud(self, asociacion, solicitud_id, accion):
        return f'/api/v1/associations/{asociacion.pk}/affiliation-requests/{solicitud_id}/{accion}/'

    def aprobar(self, admin, asociacion, solicitud, operacion=None):
        return lambda: self.post(admin, self.url_solicitud(asociacion, solicitud['id'], 'resolve'), {
            'operation_id': operacion or str(uuid.uuid4()), 'base_version': 1, 'decision': 'APPROVE',
            'motivo': MOTIVO,
        })

    def test_dos_aprobaciones_simultaneas_del_mismo_rancho_dejan_una_sola_activa(self):
        for _ in range(3):  # Varias rondas para que el orden de llegada cambie.
            primera, segunda = (self.solicitar(a) for a in self.asociaciones)
            respuestas = en_paralelo([
                self.aprobar(self.admins[0], self.asociaciones[0], primera),
                self.aprobar(self.admins[1], self.asociaciones[1], segunda),
            ])
            estados = sorted(r.status_code for r in respuestas)
            self.assertEqual(estados, [200, 409], [r.content for r in respuestas])
            perdedora = next(r for r in respuestas if r.status_code == 409)
            self.assertEqual(perdedora.json()['error']['code'], 'STATE_CONFLICT')
            activas = Afiliacion.objects.filter(ranch=self.rancho, status='ACTIVE')
            self.assertEqual(activas.count(), 1)
            ganadora = activas.get()
            perdida = Afiliacion.objects.get(pk=({primera['resource_id'], segunda['resource_id']}
                                                 - {str(ganadora.pk)}).pop())
            self.assertEqual(perdida.status, 'REJECTED')
            self.assertEqual(Solicitud.objects.get(afiliacion=perdida).status, 'CANCELLED')
            self.assertEqual(Auditoria.objects.filter(resource_id=ganadora.pk, action='RESOLVE').count(), 1)
            self.assertEqual(Auditoria.objects.filter(resource_id=perdida.pk, action='RESOLVE').count(), 0)
            # Se termina la ronda para poder repetirla con el mismo rancho.
            baja = self.post(self.dueno, f'/api/v1/ranches/{self.rancho.pk}/affiliations/{ganadora.pk}/withdraw/', {
                'operation_id': str(uuid.uuid4()), 'base_version': ganadora.version, 'motivo': MOTIVO,
            }).json()['data']
            asociacion = self.asociaciones[0] if ganadora.association_id == self.asociaciones[0].pk else self.asociaciones[1]
            admin = self.admins[self.asociaciones.index(asociacion)]
            confirmada = self.post(admin, self.url_solicitud(asociacion, baja['withdrawal_request_id'], 'confirm-withdrawal'), {
                'operation_id': str(uuid.uuid4()), 'base_version': 1, 'motivo': MOTIVO,
            })
            self.assertEqual(confirmada.status_code, 200, confirmada.content)

    def test_la_misma_aprobacion_enviada_dos_veces_a_la_vez_se_aplica_una_vez(self):
        solicitud = self.solicitar(self.asociaciones[0])
        operacion = str(uuid.uuid4())
        respuestas = en_paralelo([self.aprobar(self.admins[0], self.asociaciones[0], solicitud, operacion)] * 2)
        self.assertEqual([r.status_code for r in respuestas], [200, 200], [r.content for r in respuestas])
        self.assertEqual(respuestas[0].json()['data'], respuestas[1].json()['data'])
        self.assertEqual(Auditoria.objects.filter(resource_id=solicitud['resource_id'], action='RESOLVE').count(), 1)

    def test_la_misma_alta_enviada_dos_veces_a_la_vez_crea_una_sola_solicitud(self):
        cuerpo = {
            'operation_id': str(uuid.uuid4()), 'association_id': str(self.asociaciones[0].pk),
            'shared_sections': [], 'terms_version': TERMINOS, 'terms_accepted': True,
        }
        url = f'/api/v1/ranches/{self.rancho.pk}/affiliations/'
        respuestas = en_paralelo([lambda: self.post(self.dueno, url, cuerpo)] * 2)
        self.assertEqual([r.status_code for r in respuestas], [201, 201], [r.content for r in respuestas])
        self.assertEqual(respuestas[0].json()['data'], respuestas[1].json()['data'])
        self.assertEqual(respuestas[0].json()['meta']['receipt'], respuestas[1].json()['meta']['receipt'])
        self.assertEqual((Afiliacion.objects.count(), Solicitud.objects.count()), (1, 1))
        self.assertEqual(Operacion.objects.filter(operation_id=cuerpo['operation_id']).count(), 1)
        self.assertEqual(Auditoria.objects.filter(resource_id=respuestas[0].json()['data']['id'], action='CREATE').count(), 1)

    def afiliar(self):
        solicitud = self.solicitar(self.asociaciones[0])
        self.assertEqual(self.aprobar(self.admins[0], self.asociaciones[0], solicitud)().status_code, 200)
        return Afiliacion.objects.get(pk=solicitud['resource_id'])

    def pedir_baja(self, dueno, afiliacion, version):
        return lambda: self.post(dueno, f'/api/v1/ranches/{self.rancho.pk}/affiliations/{afiliacion.pk}/withdraw/', {
            'operation_id': str(uuid.uuid4()), 'base_version': version, 'motivo': MOTIVO,
        })

    def test_dos_duenos_piden_la_baja_a_la_vez_y_queda_una_sola_solicitud(self):
        codueno = User.objects.create_user(username='qa-conc-codueno', nombre='Codueño concurrente')
        Vinculo.objects.create(user=codueno, scope_type='RANCH', ranch=self.rancho, profile='OWNER',
                               permissions=techo('OWNER'), valid_from=timezone.now() - timedelta(days=30))
        afiliacion = self.afiliar()
        respuestas = en_paralelo([self.pedir_baja(self.dueno, afiliacion, afiliacion.version),
                                  self.pedir_baja(codueno, afiliacion, afiliacion.version)])
        self.assertEqual(sorted(r.status_code for r in respuestas), [202, 409], [r.content for r in respuestas])
        ganadora = next(r for r in respuestas if r.status_code == 202)
        perdedora = next(r for r in respuestas if r.status_code == 409)
        self.assertEqual(ganadora.json()['meta']['receipt']['status'], 'UNDER_REVIEW')
        self.assertEqual(perdedora.json()['error']['code'], 'STATE_CONFLICT')
        self.assertEqual(perdedora.json()['meta']['receipt']['status'], 'CONFLICT')
        self.assertEqual(Solicitud.objects.filter(afiliacion=afiliacion, kind='WITHDRAWAL').count(), 1)
        self.assertEqual(Auditoria.objects.filter(resource_id=afiliacion.pk, action='WITHDRAW').count(), 1)
        afiliacion.refresh_from_db()
        self.assertEqual((afiliacion.status, afiliacion.version), ('WITHDRAWAL_PENDING', 3))

    def test_el_plazo_vence_entre_la_comprobacion_previa_y_el_bloqueo(self):
        """Rama ``_VencidaDuranteLaAccion``: la comprobación previa aún no ve el vencimiento y la
        acción, ya con los bloqueos, sí. El término por plazo se hace en esa misma transacción."""
        afiliacion = self.afiliar()
        baja = self.pedir_baja(self.dueno, afiliacion, afiliacion.version)().json()['data']
        limite = timezone.now() + timedelta(seconds=2)
        Afiliacion.objects.filter(pk=afiliacion.pk).update(withdrawal_due_at=limite)
        original = A._bloquear

        def bloquear_y_dejar_pasar_el_plazo(rancho_id):
            # Toma los bloqueos y espera a que el reloj real pase la fecha límite. La comprobación
            # previa (vencer_si_corresponde) ya fijó su instante antes de bloquear, así que no la
            # termina; la acción toma su instante después de bloquear y encuentra la baja vencida.
            resultado = original(rancho_id)
            while timezone.now() <= limite:
                time.sleep(0.05)
            return resultado

        cuerpo = {'operation_id': str(uuid.uuid4()), 'base_version': 1, 'motivo': MOTIVO}
        url = self.url_solicitud(self.asociaciones[0], baja['withdrawal_request_id'], 'confirm-withdrawal')
        with mock.patch.object(A, '_bloquear', side_effect=bloquear_y_dejar_pasar_el_plazo), \
                mock.patch.object(A, 'vencer_si_corresponde', wraps=A.vencer_si_corresponde) as vencer:
            respuesta = self.post(self.admins[0], url, cuerpo)
        self.assertEqual(respuesta.status_code, 409, respuesta.content)
        self.assertEqual(respuesta.json()['error']['code'], 'STATE_CONFLICT')
        self.assertEqual(respuesta.json()['meta']['receipt']['status'], 'CONFLICT')
        # Una llamada previa que no terminó nada y otra, desde la rama, que sí terminó.
        self.assertEqual(vencer.call_count, 2)
        afiliacion.refresh_from_db()
        self.assertEqual((afiliacion.status, afiliacion.ended_at), ('ENDED', limite))
        cierres = Auditoria.objects.filter(resource_id=afiliacion.pk, action='CLOSE')
        self.assertEqual([(c.actor_type, c.system_rule) for c in cierres], [('SYSTEM', A.REGLA_VENCIMIENTO)])
        self.assertEqual(ArchivoAfiliacion.objects.filter(afiliacion=afiliacion).count(), 1)
        self.assertEqual(Operacion.objects.get(operation_id=cuerpo['operation_id']).status, 'CONFLICT')
        # Confirmado en la base real: la repetición devuelve el mismo error y acuse sin otra transición.
        repetida = self.post(self.admins[0], url, cuerpo)
        self.assertEqual((repetida.status_code, repetida.json()['meta']['receipt']),
                         (409, respuesta.json()['meta']['receipt']))
        self.assertEqual(cierres.count(), 1)

    def test_confirmacion_y_comandos_simultaneos_producen_una_sola_salida(self):
        solicitud = self.solicitar(self.asociaciones[0])
        self.assertEqual(self.aprobar(self.admins[0], self.asociaciones[0], solicitud)().status_code, 200)
        afiliacion = Afiliacion.objects.get(pk=solicitud['resource_id'])
        baja = self.post(self.dueno, f'/api/v1/ranches/{self.rancho.pk}/affiliations/{afiliacion.pk}/withdraw/', {
            'operation_id': str(uuid.uuid4()), 'base_version': afiliacion.version, 'motivo': MOTIVO,
        }).json()['data']
        limite = timezone.now() - timedelta(minutes=5)
        Afiliacion.objects.filter(pk=afiliacion.pk).update(
            withdrawal_requested_at=limite - timedelta(days=7), withdrawal_due_at=limite)
        confirmar = lambda: self.post(  # noqa: E731
            self.admins[0], self.url_solicitud(self.asociaciones[0], baja['withdrawal_request_id'], 'confirm-withdrawal'),
            {'operation_id': str(uuid.uuid4()), 'base_version': 1, 'motivo': MOTIVO})
        resultados = en_paralelo([confirmar, A.vencer_bajas_pendientes, A.vencer_bajas_pendientes, confirmar])
        for respuesta in (resultados[0], resultados[3]):
            self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (409, 'STATE_CONFLICT'))
        self.assertLessEqual(resultados[1]['terminadas'] + resultados[2]['terminadas'], 1)
        afiliacion.refresh_from_db()
        self.assertEqual((afiliacion.status, afiliacion.ended_at), ('ENDED', limite))
        cierres = Auditoria.objects.filter(resource_id=afiliacion.pk, action='CLOSE')
        self.assertEqual(cierres.count(), 1)
        self.assertEqual(cierres.get().system_rule, A.REGLA_VENCIMIENTO)
        self.assertEqual(ArchivoAfiliacion.objects.filter(afiliacion=afiliacion).count(), 1)
        self.assertEqual(Auditoria.objects.filter(resource_type='ArchivoAfiliacion').count(), 1)
