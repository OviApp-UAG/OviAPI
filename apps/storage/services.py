"""Carga, consulta y acceso temporal de evidencias privadas (API-020, ADR-005, ADR-006).

PostgreSQL y S3 no comparten transacción. La carga se parte en tres pasos para que un fallo
en cualquiera deje algo recuperable y nunca dos fotos ni una ficha repetida:

1. **Registro de carga en curso** (transacción corta). Autoriza contra el registro
   respaldado, aplica el registro central de operaciones y crea el archivo ``UPLOADING`` con
   su clave de objeto, generada por el servidor e inmutable.
2. **Bytes en el almacén** (sin transacción abierta). Si la clave ya tiene bytes se comprueba
   su huella y no se sobrescriben; si no, se escriben con escritura condicional.
3. **Confirmación** (una transacción). Vuelve a autorizar bajo bloqueo, marca el archivo
   ``AVAILABLE``, crea el vínculo tipado, completa la ficha pendiente, registra el acuse y
   escribe la auditoría.

Un fallo entre 2 y 3 deja el archivo ``UPLOADING`` con sus bytes guardados: reintentar con el
mismo ``file_id`` y los mismos bytes termina esa misma carga. La ficha nunca se toca antes
del paso 3, así que una foto fallida la deja pendiente tal como estaba.
"""
import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, ValidationError, ErrorDetail

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import instant
from apps.accounts.services import _advisory_lock
from apps.animals.models import Animal, EstanciaAnimal
from apps.auditing.services import ambito_rancho, registrar_auditoria
from apps.core.domain import require_access
from apps.core.exceptions import ERRORS, ISSUES, IdempotencyConflict, StateConflict
from apps.ranches.services import confirm_operation, lock_ranch, metadata
from apps.reproduction.models import Parto
from apps.synchronization.models import Operacion
from apps.synchronization.services import fingerprint_payload

from .backends import AlmacenNoDisponible, ObjetoYaExiste, almacen
from .images import (
    EXCESSIVE_DIMENSIONS, HASH_MISMATCH, UNREADABLE_CONTENT, UNSUPPORTED_TYPE, ImagenRechazada,
    procesar_imagen, sha256_hex,
)
from .models import EvidenceFile, EvidenceLink
from .documents import procesar_documento

logger = logging.getLogger(__name__)

OPERATION_KIND = 'FILE_UPLOAD'
#: Campo de ``Faltante`` con que las altas declaran que falta la evidencia.
CAMPO_EVIDENCIA = 'evidence_ids'
ESTADOS_INCOMPLETOS = ('PROVISIONAL', 'EVIDENCE_PENDING')


@dataclass(frozen=True)
class Proposito:
    """Qué registro respalda un propósito y qué permiso exige adjuntar y consultar."""

    codigo: str
    destino: str
    adjuntar: PermissionCode
    consultar: PermissionCode
    seccion: str


#: Propósitos que esta entrega admite en ``POST files/``. Los demás propósitos del producto
#: (corrección, filiación, clínico, oferta comercial) aún no tienen destino tipado aquí.
PROPOSITOS = {
    proposito.codigo: proposito for proposito in (
        # Evidencia del parto: respalda el parto y, con él, las fichas de sus crías (REGLAS 3.1).
        Proposito('BIRTH', 'BIRTH', PermissionCode.BIRTH_ATTACH_EVIDENCE, PermissionCode.BIRTH_READ, 'BIRTHS'),
        # Evidencia de la compra y foto de ficha: respaldan la ficha del animal (REGLAS 5.1).
        Proposito('PURCHASE', 'ANIMAL', PermissionCode.ANIMAL_CAPTURE, PermissionCode.ANIMAL_READ, 'IDENTIFICATION'),
        Proposito('ANIMAL', 'ANIMAL', PermissionCode.ANIMAL_CAPTURE, PermissionCode.ANIMAL_READ, 'IDENTIFICATION'),
    )
}


class TipoNoAdmitido(APIException):
    status_code = 415
    default_code = 'UNSUPPORTED_MEDIA_TYPE'


@dataclass(frozen=True)
class Destino:
    ranch_id: object
    animal: Animal = None
    birth: Parto = None


def _resolver_destino(actor, proposito, resource_id, *, bloquear):
    """Registro respaldado y su rancho, con el permiso de adjuntar comprobado.

    El rancho sale del registro, nunca de la petición. Un registro inexistente y uno de un
    ámbito sin acceso producen el mismo 404. Con ``bloquear`` (dentro de una transacción) toma
    los bloqueos en el orden del resto de las escrituras —rancho y vínculos, después el
    registro— y vuelve a autorizar.
    """
    if proposito.destino == 'BIRTH':
        parto = Parto.objects.filter(pk=resource_id).first()
        if parto is None:
            raise NotFound()
        ranch_id = parto.ranch_id
        require_access(actor, ranch_id, proposito.adjuntar, section=proposito.seccion)
        if bloquear:
            lock_ranch(ranch_id)
            parto = Parto.objects.select_for_update().get(pk=resource_id)
            require_access(actor, ranch_id, proposito.adjuntar, section=proposito.seccion)
        return Destino(ranch_id, birth=parto)

    def estancia_actual():
        # La evidencia se adjunta en el rancho donde está (o estuvo por última vez) el animal.
        return EstanciaAnimal.objects.filter(animal_id=resource_id).exclude(
            status='ANNULLED',
        ).order_by('-entry_date', '-created_at').first()

    estancia = estancia_actual()
    if estancia is None:
        raise NotFound()
    ranch_id = estancia.ranch_id
    require_access(actor, ranch_id, proposito.adjuntar, section=proposito.seccion)
    if bloquear:
        lock_ranch(ranch_id)
        animal = Animal.objects.select_for_update().get(pk=resource_id)
        require_access(actor, ranch_id, proposito.adjuntar, section=proposito.seccion)
        estancia = estancia_actual()
        if estancia is None or estancia.ranch_id != ranch_id:
            raise NotFound()
    else:
        animal = estancia.animal
    return Destino(ranch_id, animal=animal)


def _exigir_registro_vigente(destino):
    """Un registro anulado no recibe evidencia nueva. Se comprueba después de buscar un acuse
    previo: repetir una carga ya confirmada devuelve su resultado aunque el registro se anule después."""
    if destino.birth is not None and destino.birth.status == 'ANNULLED':
        raise StateConflict()
    if destino.animal is not None and destino.animal.registry_status == 'ANNULLED':
        raise StateConflict()


def archivo_data(archivo):
    """Tipo «Archivo» de DOC-002 §1.6.2.F. Sin clave del objeto, versión de S3 ni enlace."""
    return {
        'id': str(archivo.pk),
        'status': archivo.status,
        'content_type': archivo.content_type or None,
        'size_bytes': archivo.size_bytes,
        'sha256': archivo.stored_sha256 or None,
        'version': archivo.version,
    }


#: Motivo de rechazo -> código de ADR-002, campo e incidencia. Un rechazo es un resultado de
#: negocio conocido: se conserva y repetirlo devuelve el mismo código y mensaje (ADR-005).
RECHAZOS = {
    UNSUPPORTED_TYPE: ('UNSUPPORTED_MEDIA_TYPE', None, None),
    HASH_MISMATCH: ('VALIDATION_ERROR', 'sha256', 'INVALID_VALUE'),
    UNREADABLE_CONTENT: ('VALIDATION_ERROR', 'file', 'INVALID_FORMAT'),
    EXCESSIVE_DIMENSIONS: ('VALIDATION_ERROR', 'file', 'OUT_OF_RANGE'),
}
#: Código de ``ErrorDetail`` que el manejador común traduce a cada incidencia.
DETALLE_DRF = {'INVALID_VALUE': 'invalid', 'INVALID_FORMAT': 'invalid_format', 'OUT_OF_RANGE': 'out_of_range'}


def _lanzar_rechazo(motivo):
    codigo, campo, incidencia = RECHAZOS.get(motivo, RECHAZOS[UNREADABLE_CONTENT])
    if codigo == 'UNSUPPORTED_MEDIA_TYPE':
        raise TipoNoAdmitido()
    raise ValidationError({campo: [ErrorDetail(ISSUES[incidencia], code=DETALLE_DRF[incidencia])]})


def _error_seguro(motivo):
    """Error de ADR-002 que se conserva en el acuse rechazado: código, mensaje e incidencias."""
    codigo, campo, incidencia = RECHAZOS.get(motivo, RECHAZOS[UNREADABLE_CONTENT])
    detalles = [] if campo is None else [{'field': campo, 'code': incidencia, 'message': ISSUES[incidencia]}]
    return {'code': codigo, 'message': ERRORS[codigo][1], 'details': detalles, 'reason': motivo}


def _registrar_rechazo(actor, values, archivo, huella, motivo):
    Operacion.objects.create(
        **metadata(actor), author=actor, ranch_id=archivo.ranch_id, kind=OPERATION_KIND,
        operation_id=values['operation_id'], normalized_fingerprint=huella, received_at=timezone.now(),
        status='REJECTED', resource_id=archivo.pk, resource_version=archivo.version,
        safe_error=_error_seguro(motivo), response_data={'id': str(archivo.pk), 'status': 'REJECTED'},
    )


def _operacion_previa(actor, operation_id, huella):
    """Resultado ya registrado para esta operación: ('RECHAZO', motivo), ('REPETIR', datos) o None."""
    previa = Operacion.objects.filter(author=actor, operation_id=operation_id).first()
    if previa is None:
        return None
    if previa.kind != OPERATION_KIND or previa.normalized_fingerprint != huella:
        raise IdempotencyConflict()
    if previa.status == 'REJECTED':
        return 'RECHAZO', (previa.safe_error or {}).get('reason', UNREADABLE_CONTENT)
    return 'REPETIR', previa.response_data


def _misma_carga(archivo, actor, destino, proposito, huella):
    return (
        archivo.uploader_id == actor.pk and archivo.ranch_id == destino.ranch_id
        and archivo.purpose == proposito.codigo and archivo.upload_fingerprint == huella
    )


def _bloquear_carga(actor, values):
    _advisory_lock('business-operation', f'{actor.pk}:{values["operation_id"]}')
    _advisory_lock('evidence-file', str(values['file_id']))


def _registrar_carga(actor, values, proposito, huella, recibida, tamano, rechazo, content_type):
    """Paso 1. Devuelve ('REPETIR', datos), ('RECHAZO', motivo), ('CONFIRMAR', None) o ('CONTINUAR', clave)."""
    with transaction.atomic():
        _bloquear_carga(actor, values)
        destino = _resolver_destino(actor, proposito, values['resource_id'], bloquear=True)
        previa = _operacion_previa(actor, values['operation_id'], huella)
        if previa is not None:
            return previa
        _exigir_registro_vigente(destino)
        archivo = EvidenceFile.objects.select_for_update().filter(pk=values['file_id']).first()
        if archivo is not None:
            # Misma identidad con otro contenido, registro, propósito o autor: no es la misma carga.
            if not _misma_carga(archivo, actor, destino, proposito, huella):
                raise IdempotencyConflict()
            if archivo.status == 'REJECTED':
                # Otra operación sobre la misma carga rechazada: su resultado también se conserva.
                _registrar_rechazo(actor, values, archivo, huella, archivo.rejection_reason)
                return 'RECHAZO', archivo.rejection_reason
            if archivo.status == 'AVAILABLE':
                return 'CONFIRMAR', None
            if rechazo is None:
                archivo.save(update_fields=['updated_at'])
                return 'CONTINUAR', archivo.object_key
            archivo.status, archivo.rejection_reason, archivo.updated_by = 'REJECTED', rechazo, actor
            archivo.save(update_fields=['status', 'rejection_reason', 'updated_by', 'updated_at'])
        else:
            archivo = EvidenceFile.objects.create(
                **metadata(actor), id=values['file_id'], ranch_id=destino.ranch_id, uploader=actor,
                purpose=proposito.codigo, status='UPLOADING' if rechazo is None else 'REJECTED',
                rejection_reason=rechazo or '', content_type=content_type, size_bytes=tamano,
                input_size_bytes=tamano, input_sha256=recibida, upload_fingerprint=huella,
                # La clave la genera el servidor: no usa el nombre ni rutas del cliente, ni revela
                # el rancho a quien reciba un enlace temporal.
                object_key=f'evidencias/{values["file_id"]}/{secrets.token_hex(16)}',
            )
        if rechazo is None:
            return 'CONTINUAR', archivo.object_key
        # El rechazo conocido es un resultado durable (ADR-005): repetirlo devuelve lo mismo.
        _registrar_rechazo(actor, values, archivo, huella, rechazo)
        return 'RECHAZO', rechazo


def _asegurar_objeto(clave, imagen, recibida):
    """Paso 2. Deja los bytes en el almacén sin sobrescribir y devuelve el objeto comprobado."""
    deposito = almacen()
    try:
        # Escritura condicional primero: no exige permiso de listado para saber si la clave
        # existe y, si existe, el almacén la conserva intacta.
        objeto = deposito.guardar(
            clave, imagen.data, content_type=imagen.content_type, sha256=imagen.sha256, input_sha256=recibida,
        )
    except ObjetoYaExiste:
        objeto = deposito.consultar(clave)
    # Bytes previos: deben provenir de la misma entrada y traer huella y versión. Si no, no se
    # confirma ni se sobrescribe; la carga sigue en curso para revisión.
    if objeto is None or objeto.input_sha256 != recibida or not objeto.sha256 or not objeto.version_id:
        logger.error('Evidencias: el objeto de una carga no pudo comprobarse (huella, versión o entrada).')
        raise AlmacenNoDisponible('objeto no comprobable')
    return objeto


def _ids_evidencia(consulta):
    return sorted(str(pk) for pk in consulta.values_list('pk', flat=True))


def _adjuntar_a_ficha(actor, animal, archivo, proposito, ahora):
    """Agrega la evidencia a la ficha y recalcula su calidad. Devuelve los datos de su auditoría.

    La ficha es la misma: no se crea otro animal ni otra estancia. Deja de estar pendiente de
    evidencia solo si esa era su única carencia registrada; con otros faltantes pendientes
    sigue provisional. Nunca se fuerza ``COMPLETE`` sobre datos desconocidos.
    """
    antes = {'evidence_ids': _ids_evidencia(animal.evidence), 'estado_registro': animal.registry_status}
    animal.evidence.add(archivo)
    resueltos = 0
    for faltante in animal.faltantes.select_for_update().filter(field=CAMPO_EVIDENCIA, status='PENDING'):
        faltante.status, faltante.resolved_at, faltante.updated_by = 'RESOLVED', ahora, actor
        faltante.resolution_reason = f'Evidencia disponible: archivo {archivo.pk}'
        faltante.version += 1
        faltante.save(update_fields=['status', 'resolved_at', 'resolution_reason', 'version', 'updated_by', 'updated_at'])
        resueltos += 1
    esperaba_parto = animal.registry_status == 'EVIDENCE_PENDING' and proposito.codigo == 'BIRTH'
    if animal.registry_status in ESTADOS_INCOMPLETOS and (resueltos or esperaba_parto):
        quedan = animal.faltantes.filter(status='PENDING').exists()
        animal.registry_status = 'PROVISIONAL' if quedan else 'COMPLETE'
    version_antes = animal.version
    animal.version += 1
    animal.updated_by = actor
    animal.save(update_fields=['registry_status', 'version', 'updated_by', 'updated_at'])
    despues = {'evidence_ids': _ids_evidencia(animal.evidence), 'estado_registro': animal.registry_status}
    return {'recurso': animal, 'antes': antes, 'despues': despues,
            'version_antes': version_antes, 'version_despues': animal.version}


def _vincular(actor, archivo, destino, proposito, ahora):
    """Crea el vínculo tipado y lo aplica a las fichas. Devuelve los eventos por auditar."""
    eventos = []
    if destino.birth is not None:
        previos = _ids_evidencia(EvidenceFile.objects.filter(
            links__birth=destino.birth, links__unlinked_at__isnull=True))
        EvidenceLink.objects.create(
            **metadata(actor), file=archivo, ranch_id=destino.ranch_id, purpose=proposito.codigo,
            birth=destino.birth, linked_at=ahora,
        )
        eventos.append({'recurso': destino.birth, 'antes': {'evidence_ids': previos},
                        'despues': {'evidence_ids': sorted([*previos, str(archivo.pk)])},
                        'version_antes': None, 'version_despues': None})
        # La foto del parto sirve para su conjunto de crías (REGLAS 3.1).
        crias = Animal.objects.select_for_update(of=('self',)).filter(nacimiento__birth=destino.birth).order_by('pk')
        eventos.extend(_adjuntar_a_ficha(actor, cria, archivo, proposito, ahora) for cria in crias)
    else:
        EvidenceLink.objects.create(
            **metadata(actor), file=archivo, ranch_id=destino.ranch_id, purpose=proposito.codigo,
            animal=destino.animal, linked_at=ahora,
        )
        eventos.append(_adjuntar_a_ficha(actor, destino.animal, archivo, proposito, ahora))
    return eventos


def _confirmar(actor, values, proposito, huella, objeto, content_type, request_id):
    """Paso 3. Archivo disponible, vínculo, ficha, acuse y auditoría en una sola transacción."""
    with transaction.atomic():
        _bloquear_carga(actor, values)
        destino = _resolver_destino(actor, proposito, values['resource_id'], bloquear=True)
        previa = _operacion_previa(actor, values['operation_id'], huella)
        if previa is not None:
            return previa
        _exigir_registro_vigente(destino)
        archivo = EvidenceFile.objects.select_for_update().filter(pk=values['file_id']).first()
        if archivo is None or not _misma_carga(archivo, actor, destino, proposito, huella):
            raise IdempotencyConflict()
        if archivo.status == 'REJECTED':
            return 'RECHAZO', archivo.rejection_reason
        eventos = None
        if archivo.status == 'UPLOADING':
            if objeto is None:
                raise AlmacenNoDisponible('carga sin objeto comprobado')
            ahora = timezone.now()
            archivo.status, archivo.confirmed_at, archivo.updated_by = 'AVAILABLE', ahora, actor
            archivo.content_type, archivo.size_bytes = content_type, objeto.size_bytes
            archivo.stored_sha256, archivo.object_version = objeto.sha256, objeto.version_id
            archivo.save(update_fields=[
                'status', 'confirmed_at', 'content_type', 'size_bytes', 'stored_sha256', 'object_version',
                'updated_by', 'updated_at',
            ])
            eventos = _vincular(actor, archivo, destino, proposito, ahora)
        # Con el archivo ya disponible (otra operación lo confirmó) solo se registra el acuse:
        # la misma identidad y contenido no crean otro archivo ni otro vínculo.
        datos = archivo_data(archivo)
        ranch = archivo.ranch
        operacion = confirm_operation(actor, ranch, OPERATION_KIND, values, huella, archivo, datos)
        if eventos is not None:
            ambito = ambito_rancho(ranch)
            registrar_auditoria(
                ambito=ambito, recurso=archivo, accion='CREATE', actor=actor, operacion=operacion,
                request_id=request_id, version_despues=archivo.version,
                despues={'purpose': archivo.purpose, 'status': archivo.status,
                         'content_type': archivo.content_type, 'size_bytes': archivo.size_bytes},
            )
            for evento in eventos:
                registrar_auditoria(
                    ambito=ambito, recurso=evento['recurso'], accion='LINK_EVIDENCE', actor=actor,
                    operacion=operacion, request_id=request_id, antes=evento['antes'], despues=evento['despues'],
                    version_antes=evento['version_antes'], version_despues=evento['version_despues'],
                )
        return 'REPETIR', datos


def cargar_evidencia(actor, values, contenido, request_id):
    """Recibe una imagen para un registro autorizado y devuelve el archivo disponible.

    ``values`` trae ``file_id``, ``operation_id``, ``resource_id``, ``purpose`` y ``sha256``
    ya validados; ``contenido`` son los bytes recibidos, dentro del límite de tamaño. Lanza
    los errores de ADR-002 y ``AlmacenNoDisponible`` si el almacén falla (la carga queda en
    curso y se retoma con la misma petición).
    """
    proposito = PROPOSITOS[values['purpose']]
    # Antes de procesar bytes: sin acceso al registro no hay validación, acuse ni detalle.
    _resolver_destino(actor, proposito, values['resource_id'], bloquear=False)
    recibida = sha256_hex(contenido)
    huella = fingerprint_payload({
        'kind': OPERATION_KIND, 'file_id': values['file_id'], 'resource_id': values['resource_id'],
        'purpose': proposito.codigo, 'declared_sha256': values['sha256'], 'received_sha256': recibida,
        'size_bytes': len(contenido),
    })
    imagen, rechazo = None, None
    if values['sha256'] != recibida:
        rechazo = HASH_MISMATCH
    else:
        try:
            imagen = procesar_documento(contenido)
        except ImagenRechazada as exc:
            rechazo = exc.motivo
    content_type = imagen.content_type if imagen is not None else ''
    resultado, detalle = _registrar_carga(
        actor, values, proposito, huella, recibida, len(contenido), rechazo, content_type,
    )
    if resultado in ('CONTINUAR', 'CONFIRMAR'):
        objeto = _asegurar_objeto(detalle, imagen, recibida) if resultado == 'CONTINUAR' else None
        resultado, detalle = _confirmar(actor, values, proposito, huella, objeto, content_type, request_id)
    if resultado == 'RECHAZO':
        _lanzar_rechazo(detalle)
    return detalle


def _registro_en_el_rancho(vinculo, ranch_id):
    """El registro respaldado sigue siendo un registro de ese rancho: el parto ocurrió ahí, o el
    animal conserva ahí una estancia no anulada (la misma regla con que se consulta su ficha)."""
    if vinculo.birth_id is not None:
        return vinculo.birth.ranch_id == ranch_id
    return EstanciaAnimal.objects.filter(animal_id=vinculo.animal_id, ranch_id=ranch_id).exclude(status='ANNULLED').exists()


def _archivo_autorizado(actor, file_id):
    """Archivo que el actor puede consultar hoy. Uno ajeno responde igual que uno inexistente."""
    archivo = EvidenceFile.objects.filter(pk=file_id).first()
    proposito = PROPOSITOS.get(archivo.purpose) if archivo is not None else None
    if proposito is None:
        raise NotFound()
    vinculos = list(archivo.links.filter(unlinked_at__isnull=True)) if archivo.status == 'AVAILABLE' else []
    vinculado = bool(vinculos)
    if vinculado:
        # Permiso actual, no el que hubo al cargar, sobre el rancho donde el registro quedó
        # respaldado; y el registro debe seguir perteneciendo a ese rancho.
        require_access(actor, archivo.ranch_id, proposito.consultar, section=proposito.seccion)
        if not any(_registro_en_el_rancho(vinculo, archivo.ranch_id) for vinculo in vinculos):
            raise NotFound()
    else:
        # Sin vínculo durable no es evidencia de ningún registro: solo su autor ve la carga.
        if archivo.uploader_id != actor.pk:
            raise NotFound()
        require_access(actor, archivo.ranch_id, proposito.adjuntar, section=proposito.seccion)
    return archivo, vinculado


def consultar_archivo(actor, file_id):
    archivo, _ = _archivo_autorizado(actor, file_id)
    return archivo_data(archivo)


def enlace_descarga(actor, file_id):
    """Enlace S3 de solo lectura a la versión confirmada, vigente a lo sumo 300 segundos."""
    archivo, vinculado = _archivo_autorizado(actor, file_id)
    if not vinculado:
        raise StateConflict()
    vigencia = settings.EVIDENCE_URL_TTL_SECONDS
    # Se calcula antes de firmar, para no informar un vencimiento posterior al del enlace.
    vence = timezone.now() + timedelta(seconds=vigencia)
    url = almacen().enlace_temporal(
        archivo.object_key, archivo.object_version, content_type=archivo.content_type, ttl_seconds=vigencia,
    )
    return {'url': url, 'expires_at': instant(vence), 'file_id': str(archivo.pk), 'version': archivo.version}
