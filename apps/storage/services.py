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
from django.db.models import F, Q
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, ValidationError, ErrorDetail

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import instant
from apps.accounts.services import _advisory_lock
from apps.animals.models import Animal, EstanciaAnimal
from apps.auditing.services import ambito_rancho, registrar_auditoria
from apps.core.domain import evidence_for, require_access
from apps.core.exceptions import ERRORS, ISSUES, IdempotencyConflict, StateConflict, VersionConflict
from apps.ranches.services import confirm_operation, lock_ranch, metadata
from apps.reproduction.models import Parto
from apps.synchronization.models import Operacion
from apps.synchronization.services import fingerprint_payload

from .backends import AlmacenNoDisponible, ObjetoYaExiste, almacen
from .images import (
    EXCESSIVE_DIMENSIONS, HASH_MISMATCH, UNREADABLE_CONTENT, UNSUPPORTED_TYPE, ImagenRechazada,
    procesar_imagen, sha256_hex,
)
from .models import EvidenceFile, EvidenceLink, NUTRITION_FORMULA_REVIEW, NUTRITION_PROFILE_REVIEW, SHA256_REGEX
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
    profesional: bool = False


#: Propósitos admitidos en ``POST files/``, cada uno acotado a su destino y sección.
PROPOSITOS = {
    proposito.codigo: proposito for proposito in (
        # Evidencia del parto: respalda el parto y, con él, las fichas de sus crías (REGLAS 3.1).
        Proposito('BIRTH', 'BIRTH', PermissionCode.BIRTH_ATTACH_EVIDENCE, PermissionCode.BIRTH_READ, 'BIRTHS'),
        # Evidencia de la compra y foto de ficha: respaldan la ficha del animal (REGLAS 5.1).
        Proposito('PURCHASE', 'ANIMAL', PermissionCode.ANIMAL_CAPTURE, PermissionCode.ANIMAL_READ, 'IDENTIFICATION'),
        Proposito('ANIMAL', 'ANIMAL', PermissionCode.ANIMAL_CAPTURE, PermissionCode.ANIMAL_READ, 'IDENTIFICATION'),
        Proposito('CORRECTION', 'BIRTH', PermissionCode.CORRECTION_REQUEST, PermissionCode.BIRTH_READ, 'BIRTHS'),
        Proposito('FILIATION', 'ANIMAL', PermissionCode.CORRECTION_REQUEST, PermissionCode.ANIMAL_READ, 'FILIATION'),
        Proposito('GENETIC', 'ANIMAL', PermissionCode.CORRECTION_REQUEST, PermissionCode.ANIMAL_READ, 'FILIATION'),
        Proposito('CLINICAL', 'ANIMAL', PermissionCode.REPRODUCTION_VALIDATE_APTITUDE, PermissionCode.REPRODUCTION_READ,
                  'REPRODUCTION', profesional=True),
        Proposito('REPRODUCTIVE_ASSESSMENT', 'ANIMAL', PermissionCode.REPRODUCTION_VALIDATE_APTITUDE,
                  PermissionCode.REPRODUCTION_READ, 'REPRODUCTION', profesional=True),
        Proposito('MOVEMENT', 'ANIMAL', PermissionCode.MOVEMENT_CONFIRM, PermissionCode.MOVEMENT_READ, 'INVENTORY'),
        Proposito('SALE', 'ANIMAL', PermissionCode.MOVEMENT_CONFIRM, PermissionCode.MOVEMENT_READ, 'INVENTORY'),
        Proposito('COMMERCIAL', 'ANIMAL', PermissionCode.MOVEMENT_DRAFT, PermissionCode.MOVEMENT_READ, 'INVENTORY'),
        Proposito(NUTRITION_PROFILE_REVIEW, 'profile_version', PermissionCode.NUTRITION_VALIDATE,
                  PermissionCode.NUTRITION_VALIDATE, 'NUTRITION', profesional=True),
        Proposito(NUTRITION_FORMULA_REVIEW, 'formula_version', PermissionCode.NUTRITION_VALIDATE,
                  PermissionCode.NUTRITION_VALIDATE, 'NUTRITION', profesional=True),
    )
}

TIPOS_ACUSE = {'BIRTH': ('BIRTH_CREATE', 'BIRTH_REVIEW'), 'ANIMAL': ('ANIMAL_PURCHASE',)}
NUTRITION_PURPOSES = {NUTRITION_PROFILE_REVIEW, NUTRITION_FORMULA_REVIEW}


def evidence_by_animal(ranch_id, ids, purposes, animal_ids):
    files = {file.pk: file for file in evidence_for(ranch_id, ids, purposes)}
    if not files:
        return {}
    links = EvidenceLink.objects.filter(ranch_id=ranch_id, animal_id__in=animal_ids,
        unlinked_at__isnull=True, purpose=F('file__purpose'), file_id__in=files).values_list('animal_id', 'file_id')
    linked, grouped = set(), {}
    for animal_id, file_id in links:
        linked.add(file_id)
        grouped.setdefault(animal_id, []).append(files[file_id])
    if linked != files.keys():
        raise ValidationError({'evidence_ids': 'La evidencia debe respaldar al animal de este registro.'})
    return grouped


def nutrition_review_evidence(ranch_id, version, evidence_ids):
    """Resuelve el informe confirmado de la versión que se está revisando."""
    from apps.nutrition.models import FormulaVersion, NutritionProfileVersion

    if isinstance(version, NutritionProfileVersion):
        purpose = NUTRITION_PROFILE_REVIEW
    elif isinstance(version, FormulaVersion):
        purpose = NUTRITION_FORMULA_REVIEW
    else:
        raise TypeError('Se requiere una versión nutricional.')
    if not evidence_ids or len(set(evidence_ids)) != len(evidence_ids):
        raise ValidationError({'evidence_ids': 'Adjunta al menos un informe de revisión, sin repetidos.'})

    target_field = PROPOSITOS[purpose].destino
    links = EvidenceLink.objects.filter(
        file_id__in=evidence_ids, ranch_id=ranch_id, purpose=purpose, unlinked_at__isnull=True,
        file__ranch_id=ranch_id, file__purpose=purpose, file__status=EvidenceFile.Status.AVAILABLE,
        file__confirmed_at__isnull=False, file__content_type='application/pdf', file__size_bytes__gt=0,
        file__stored_sha256__regex=SHA256_REGEX,
        **{f'{target_field}_id': version.pk, f'{target_field}__ranch_id': ranch_id},
    ).exclude(file__object_version='').select_related('file')
    by_file = {link.file_id: link for link in links}
    if len(by_file) != len(evidence_ids):
        raise ValidationError({'evidence_ids': 'Cada informe debe ser un PDF confirmado y vinculado a esta versión.'})
    return [by_file[file_id] for file_id in evidence_ids]


class TipoNoAdmitido(APIException):
    status_code = 415
    default_code = 'UNSUPPORTED_MEDIA_TYPE'


@dataclass(frozen=True)
class Destino:
    ranch_id: object
    animal: Animal = None
    birth: Parto = None
    import_unit: object = None
    nutrition_version: object = None


def _recurso_del_acuse(actor, proposito, operation_id):
    """Devuelve únicamente la referencia aplicada de un acuse propio del tipo esperado."""
    acuse = Operacion.objects.filter(
        author=actor, operation_id=operation_id, kind__in=TIPOS_ACUSE[proposito.destino],
        status__in=('CONFIRMED', 'EVIDENCE_PENDING'), resource_id__isnull=False,
    ).values_list('kind', 'resource_id', 'ranch_id').first()
    if acuse is None:
        raise NotFound()
    kind, resource_id, ranch_id = acuse
    if kind == 'BIRTH_REVIEW':
        from apps.reproduction.reservation_models import BirthReview

        resource_id = BirthReview.objects.filter(
            pk=resource_id, ranch_id=ranch_id, status='CONFIRMED',
        ).values_list('admitted_birth_id', flat=True).first()
        if resource_id is None:
            raise NotFound()
    return resource_id, ranch_id


def _resolver_destino(actor, proposito, resource_id, *, bloquear):
    """Registro respaldado y su rancho, con el permiso de adjuntar comprobado.

    El rancho sale del registro, nunca de la petición. Un registro inexistente y uno de un
    ámbito sin acceso producen el mismo 404. Con ``bloquear`` (dentro de una transacción) toma
    los bloqueos en el orden del resto de las escrituras —rancho y vínculos, después el
    registro— y vuelve a autorizar.
    """
    if proposito.codigo in NUTRITION_PURPOSES:
        from apps.nutrition.models import FormulaVersion, NutritionProfileVersion

        model = NutritionProfileVersion if proposito.codigo == NUTRITION_PROFILE_REVIEW else FormulaVersion
        versions = model.objects.filter(pk=resource_id)
        ranch_id = versions.values_list('ranch_id', flat=True).first()
        if ranch_id is None:
            raise NotFound()
        require_access(actor, ranch_id, proposito.adjuntar, section=proposito.seccion, professional=True)
        if bloquear:
            lock_ranch(ranch_id)
            versions = versions.select_for_update()
        version = versions.filter(ranch_id=ranch_id).first()
        if version is None:
            raise NotFound()
        if bloquear:
            require_access(actor, ranch_id, proposito.adjuntar, section=proposito.seccion, professional=True)
        return Destino(ranch_id, nutrition_version=version)

    if proposito.destino == 'BIRTH':
        parto = Parto.objects.filter(pk=resource_id).first()
        if parto is None:
            resource_id, rancho_acuse = _recurso_del_acuse(actor, proposito, resource_id)
            parto = Parto.objects.filter(pk=resource_id, ranch_id=rancho_acuse).first()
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
        resource_id, rancho_acuse = _recurso_del_acuse(actor, proposito, resource_id)
        estancia = estancia_actual()
        if estancia is None or estancia.ranch_id != rancho_acuse:
            raise NotFound()
    ranch_id = estancia.ranch_id
    require_access(actor, ranch_id, proposito.adjuntar, section=proposito.seccion, professional=proposito.profesional)
    if bloquear:
        lock_ranch(ranch_id)
        animal = Animal.objects.select_for_update().get(pk=resource_id)
        require_access(actor, ranch_id, proposito.adjuntar, section=proposito.seccion, professional=proposito.profesional)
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


def _huella_de_carga(values, recibida, tamano):
    return fingerprint_payload({
        'kind': OPERATION_KIND, 'file_id': values['file_id'], 'resource_id': values['resource_id'],
        'purpose': values['purpose'], 'declared_sha256': values['sha256'], 'received_sha256': recibida,
        'size_bytes': tamano,
        **{key: values[key] for key in ('replaces_file_id', 'base_version', 'motivo', 'historical_capture_id', 'import_unit_id') if key in values},
    })


def _misma_carga(archivo, actor, destino, proposito, huella, values):
    if (archivo.uploader_id != actor.pk or archivo.ranch_id != destino.ranch_id
            or archivo.purpose != proposito.codigo):
        return False
    if archivo.upload_fingerprint == huella:
        return True
    if ('historical_capture_id' not in values or archivo.status != 'UPLOADING'
            or archivo.input_sha256 != values['sha256'] or archivo.input_size_bytes != values['historical_input_size']):
        return False
    # Una carga normal puede haber dejado los bytes en curso antes del retiro.
    # Solo se reconoce su huella exacta con referencia al mismo registro o a su acuse.
    resource = destino.birth if destino.birth is not None else destino.animal
    normal = {key: values[key] for key in ('file_id', 'purpose', 'sha256')}
    return any(archivo.upload_fingerprint == _huella_de_carga(
        {**normal, 'resource_id': reference}, archivo.input_sha256, archivo.input_size_bytes,
    ) for reference in (resource.pk, values['resource_id']))


def _bloquear_carga(actor, values):
    _advisory_lock('business-operation', f'{actor.pk}:{values["operation_id"]}')
    _advisory_lock('evidence-file', str(values['file_id']))


def _vinculo_a_sustituir(actor, values, destino, proposito):
    anterior = values.get('replaces_file_id')
    if anterior is None:
        return None
    if proposito.codigo == 'COMMERCIAL':
        raise ValidationError({'replaces_file_id': 'Actualiza las fotos en la oferta.'})
    if proposito.codigo in NUTRITION_PURPOSES:
        raise ValidationError({'replaces_file_id': 'Los informes de revisión conservan su vínculo original.'})
    from apps.associations.services import regla_edicion_parto, requiere_correccion_animal

    require_access(actor, destino.ranch_id, PermissionCode.ANIMAL_EDIT_DIRECT, section=proposito.seccion)
    protegido = (regla_edicion_parto(destino.birth).requiere_correccion_institucional if destino.birth is not None
                 else requiere_correccion_animal(destino.ranch_id, destino.animal))
    if protegido:
        raise StateConflict()
    vinculo = EvidenceLink.objects.select_for_update(of=('self',)).filter(
        file_id=anterior, file__ranch_id=destino.ranch_id, file__status='AVAILABLE',
        ranch_id=destino.ranch_id, purpose=proposito.codigo, birth=destino.birth, animal=destino.animal,
    ).order_by('-linked_at', 'pk').first()
    if vinculo is None:
        raise NotFound()
    if vinculo.unlinked_at is not None or vinculo.version != values['base_version']:
        raise VersionConflict()
    return vinculo


def validate_birth_evidence_replacement(ranch, birth, old_file_id, new_file_id, *, lock=False):
    """Both files must already back this birth in its own ranch."""
    if old_file_id == new_file_id:
        raise ValidationError({'evidence_replace': 'La sustitución requiere otro archivo.'})
    links = EvidenceLink.objects.filter(ranch=ranch, birth=birth, purpose='BIRTH',
        file_id__in=(old_file_id, new_file_id), file__ranch=ranch, file__status='AVAILABLE',
        unlinked_at__isnull=True).order_by('pk')
    if lock:
        links = links.select_for_update(of=('self',))
    by_file = {link.file_id: link for link in links}
    if old_file_id not in by_file or new_file_id not in by_file:
        raise ValidationError({'evidence_replace': 'Acredita los dos archivos sobre el mismo parto.'})
    old, new = by_file[old_file_id], by_file[new_file_id]
    if new.replaces_link_id is not None or new.resolution_id is not None or old.linked_at > new.linked_at:
        raise StateConflict()
    return old, new


def replace_reviewed_birth_evidence(actor, ranch, birth, old_file_id, new_file_id, *, operation, request_id, reason):
    """Apply the exact pair selected in an institutional birth correction."""
    old, new = validate_birth_evidence_replacement(ranch, birth, old_file_id, new_file_id, lock=True)
    now = timezone.now()
    old_version, new_version = old.version, new.version
    old.unlinked_at = now
    new.replaces_link = old
    new.resolution_id = operation.pk
    for link in (old, new):
        link.version += 1
        link.updated_by = actor
    old.save(update_fields=['unlinked_at', 'version', 'updated_by', 'updated_at'])
    new.save(update_fields=['replaces_link', 'resolution_id', 'version', 'updated_by', 'updated_at'])
    for link, previous, before, after in (
        (old, old_version, {'unlinked_at': None}, {'unlinked_at': now.isoformat()}),
        (new, new_version, {'replaces_link_id': None}, {'replaces_link_id': str(old.pk)}),
    ):
        registrar_auditoria(ambito=ambito_rancho(ranch), recurso=link, accion='CORRECT', actor=actor,
            operacion=operation, resolution_id=operation.pk, request_id=request_id, motivo=reason,
            antes=before, despues=after, version_antes=previous, version_despues=link.version)
    offspring = Animal.objects.select_for_update(of=('self',)).filter(nacimiento__birth=birth).order_by('pk')
    for animal in offspring:
        if not _ficha_vigente_en_rancho(animal, ranch.pk):
            continue
        change = _adjuntar_a_ficha(actor, animal, new.file, PROPOSITOS['BIRTH'], now, old)
        registrar_auditoria(ambito=ambito_rancho(ranch), recurso=animal, accion='LINK_EVIDENCE', actor=actor,
            operacion=operation, resolution_id=operation.pk, request_id=request_id, motivo=reason,
            antes=change['antes'], despues=change['despues'], version_antes=change['version_antes'],
            version_despues=change['version_despues'])


def _registrar_carga(actor, values, proposito, huella, recibida, tamano, rechazo, content_type, resolve_destination):
    """Paso 1. Devuelve ('REPETIR', datos), ('RECHAZO', motivo), ('CONFIRMAR', None) o ('CONTINUAR', clave)."""
    with transaction.atomic():
        _bloquear_carga(actor, values)
        destino = resolve_destination(actor, proposito, values['resource_id'], bloquear=True)
        previa = _operacion_previa(actor, values['operation_id'], huella)
        if previa is not None:
            return previa
        if 'historical_capture_id' not in values:
            _exigir_registro_vigente(destino)
        archivo = EvidenceFile.objects.select_for_update().filter(pk=values['file_id']).first()
        if archivo is not None:
            # Misma identidad con otro contenido, registro, propósito o autor: no es la misma carga.
            if not _misma_carga(archivo, actor, destino, proposito, huella, values):
                raise IdempotencyConflict()
            if archivo.status == 'REJECTED':
                # Otra operación sobre la misma carga rechazada: su resultado también se conserva.
                _registrar_rechazo(actor, values, archivo, huella, archivo.rejection_reason)
                return 'RECHAZO', archivo.rejection_reason
            if archivo.status == 'AVAILABLE':
                return 'CONFIRMAR', None
            _vinculo_a_sustituir(actor, values, destino, proposito)
            if rechazo is None:
                archivo.save(update_fields=['updated_at'])
                return 'CONTINUAR', archivo.object_key
            archivo.status, archivo.rejection_reason, archivo.updated_by = 'REJECTED', rechazo, actor
            archivo.save(update_fields=['status', 'rejection_reason', 'updated_by', 'updated_at'])
        else:
            _vinculo_a_sustituir(actor, values, destino, proposito)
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
    if (objeto is None or objeto.input_sha256 != recibida or objeto.sha256 != imagen.sha256
            or objeto.size_bytes != len(imagen.data) or not objeto.version_id):
        logger.error('Evidencias: el objeto de una carga no pudo comprobarse (huella, versión o entrada).')
        raise AlmacenNoDisponible('objeto no comprobable')
    return objeto


def _ids_evidencia(consulta):
    return sorted(str(pk) for pk in consulta.values_list('pk', flat=True))


def _adjuntar_a_ficha(actor, animal, archivo, proposito, ahora, anterior=None):
    """Agrega la evidencia a la ficha y recalcula su calidad. Devuelve los datos de su auditoría.

    La ficha es la misma: no se crea otro animal ni otra estancia. Deja de estar pendiente de
    evidencia solo si esa era su única carencia registrada; con otros faltantes pendientes
    sigue provisional. Nunca se fuerza ``COMPLETE`` sobre datos desconocidos.
    """
    antes = {'evidence_ids': _ids_evidencia(animal.evidence), 'estado_registro': animal.registry_status}
    animal.evidence.add(archivo)
    if anterior is not None and not EvidenceLink.objects.filter(
        Q(animal=animal) | Q(birth__crias__animal=animal), file_id=anterior.file_id, unlinked_at__isnull=True,
    ).exists():
        animal.evidence.remove(anterior.file_id)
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


def _vincular(actor, archivo, destino, proposito, ahora, anterior=None, *, historical=False):
    """Crea el vínculo tipado y lo aplica a las fichas. Devuelve los eventos por auditar."""
    eventos = []
    if destino.nutrition_version is not None:
        version = destino.nutrition_version
        vinculo = EvidenceLink.objects.create(
            **metadata(actor), file=archivo, ranch_id=destino.ranch_id, purpose=proposito.codigo,
            linked_at=ahora, **{proposito.destino: version},
        )
        return [{'recurso': vinculo, 'antes': {},
                 'despues': {'version_resource_id': str(version.pk), 'file_id': str(archivo.pk),
                             'purpose': proposito.codigo},
                 'version_antes': None, 'version_despues': vinculo.version}]
    if anterior is not None:
        anterior.unlinked_at = ahora
        anterior.updated_by = actor
        anterior.version += 1
        anterior.save(update_fields=['unlinked_at', 'updated_by', 'version', 'updated_at'])
    if destino.birth is not None:
        previos = _ids_evidencia(EvidenceFile.objects.filter(
            links__birth=destino.birth, links__purpose=proposito.codigo, links__unlinked_at__isnull=True))
        EvidenceLink.objects.create(
            **metadata(actor), file=archivo, ranch_id=destino.ranch_id, purpose=proposito.codigo,
            birth=destino.birth, linked_at=ahora, replaces_link=anterior,
        )
        anteriores = sorted([*previos, str(anterior.file_id)]) if anterior is not None else previos
        eventos.append({'recurso': destino.birth, 'antes': {'evidence_ids': anteriores},
                        'despues': {'evidence_ids': sorted([*previos, str(archivo.pk)])},
                        'version_antes': None, 'version_despues': None})
        # La foto del parto sirve para su conjunto de crías (REGLAS 3.1).
        if proposito.codigo != 'BIRTH':
            return eventos
        crias = Animal.objects.select_for_update(of=('self',)).filter(nacimiento__birth=destino.birth).order_by('pk')
        if historical:
            # Se bloquea cada ficha antes de decidir si aún pertenece al rancho del parto.
            crias = ([cria for cria in crias if _ficha_vigente_en_rancho(cria, destino.ranch_id)]
                     if destino.birth.status == 'CONFIRMED' else [])
        eventos.extend(_adjuntar_a_ficha(actor, cria, archivo, proposito, ahora, anterior) for cria in crias)
    else:
        vinculo = EvidenceLink.objects.create(
            **metadata(actor), file=archivo, ranch_id=destino.ranch_id, purpose=proposito.codigo,
            animal=destino.animal, linked_at=ahora, replaces_link=anterior,
        )
        if proposito.codigo in ('ANIMAL', 'PURCHASE') and (
                not historical or _ficha_vigente_en_rancho(destino.animal, destino.ranch_id)):
            eventos.append(_adjuntar_a_ficha(actor, destino.animal, archivo, proposito, ahora, anterior))
        elif proposito.codigo not in ('ANIMAL', 'PURCHASE'):
            eventos.append({'recurso': vinculo, 'antes': {},
                            'despues': {'animal_id': str(destino.animal.pk), 'file_id': str(archivo.pk),
                                        'purpose': proposito.codigo},
                            'version_antes': None, 'version_despues': vinculo.version})
    return eventos


def _ficha_vigente_en_rancho(animal, ranch_id):
    return animal.registry_status != 'ANNULLED' and EstanciaAnimal.objects.filter(
        animal=animal, ranch_id=ranch_id, status='OPEN', exit_date__isnull=True,
    ).exists()


def _confirmar(actor, values, proposito, huella, objeto, content_type, request_id, resolve_destination):
    """Paso 3. Archivo disponible, vínculo, ficha, acuse y auditoría en una sola transacción."""
    with transaction.atomic():
        _bloquear_carga(actor, values)
        destino = resolve_destination(actor, proposito, values['resource_id'], bloquear=True)
        previa = _operacion_previa(actor, values['operation_id'], huella)
        if previa is not None:
            return previa
        if 'historical_capture_id' not in values:
            _exigir_registro_vigente(destino)
        archivo = EvidenceFile.objects.select_for_update().filter(pk=values['file_id']).first()
        if archivo is None or not _misma_carga(archivo, actor, destino, proposito, huella, values):
            raise IdempotencyConflict()
        if archivo.status == 'REJECTED':
            return 'RECHAZO', archivo.rejection_reason
        eventos = None
        if archivo.status == 'UPLOADING':
            anterior = _vinculo_a_sustituir(actor, values, destino, proposito)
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
            if destino.import_unit is None:
                eventos = _vincular(actor, archivo, destino, proposito, ahora, anterior,
                                    historical='historical_capture_id' in values)
            else:
                from apps.imports.birth_evidence import link_upload
                eventos = link_upload(destino.import_unit, archivo, actor, ahora)
        # Con el archivo ya disponible (otra operación lo confirmó) solo se registra el acuse:
        # la misma identidad y contenido no crean otro archivo ni otro vínculo.
        datos = archivo_data(archivo)
        ranch = archivo.ranch
        operacion = confirm_operation(actor, ranch, OPERATION_KIND, values, huella, archivo, datos)
        if 'historical_capture_id' in values:
            operacion.offline_authorization_id = values['historical_authorization_id']
            operacion.device_id = values['historical_device_id']
            operacion.response_data = {**datos, '_historical_evidence': True}
            operacion.save(update_fields=['offline_authorization', 'device_id', 'response_data'])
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
                    motivo=values.get('motivo', ''),
                )
        return 'REPETIR', datos


def cargar_evidencia(actor, values, contenido, request_id, *, historical_destination=None, import_destination=None):
    """Recibe una imagen para un registro autorizado y devuelve el archivo disponible.

    ``values`` trae ``file_id``, ``operation_id``, ``resource_id``, ``purpose`` y ``sha256``
    ya validados; ``contenido`` son los bytes recibidos, dentro del límite de tamaño. Lanza
    los errores de ADR-002 y ``AlmacenNoDisponible`` si el almacén falla (la carga queda en
    curso y se retoma con la misma petición).
    """
    proposito = PROPOSITOS[values['purpose']]
    pdf_only = proposito.codigo in NUTRITION_PURPOSES
    if pdf_only and (historical_destination or import_destination):
        raise ValidationError({'purpose': 'La evidencia de revisión nutricional se adjunta en línea.'})
    resolve_destination = historical_destination or import_destination or _resolver_destino
    # Antes de procesar bytes: sin acceso al registro no hay validación, acuse ni detalle.
    resolve_destination(actor, proposito, values['resource_id'], bloquear=False)
    recibida = sha256_hex(contenido)
    if historical_destination:
        values = {**values, 'historical_input_size': len(contenido)}
    huella = _huella_de_carga(values, recibida, len(contenido))
    imagen, rechazo = None, None
    if values['sha256'] != recibida:
        rechazo = HASH_MISMATCH
    elif pdf_only and not contenido.startswith(b'%PDF-'):
        rechazo = UNSUPPORTED_TYPE
    else:
        try:
            image_only = historical_destination or import_destination or proposito.codigo == 'COMMERCIAL'
            procesar = procesar_imagen if image_only else procesar_documento
            imagen = procesar(contenido)
        except ImagenRechazada as exc:
            rechazo = exc.motivo
    content_type = imagen.content_type if imagen is not None else ''
    resultado, detalle = _registrar_carga(
        actor, values, proposito, huella, recibida, len(contenido), rechazo, content_type, resolve_destination,
    )
    if resultado in ('CONTINUAR', 'CONFIRMAR'):
        objeto = _asegurar_objeto(detalle, imagen, recibida) if resultado == 'CONTINUAR' else None
        resultado, detalle = _confirmar(actor, values, proposito, huella, objeto, content_type, request_id, resolve_destination)
    if resultado == 'RECHAZO':
        _lanzar_rechazo(detalle)
    return detalle


def _registro_en_el_rancho(vinculo, ranch_id):
    """El registro respaldado sigue siendo un registro de ese rancho: el parto ocurrió ahí, o el
    animal conserva ahí una estancia no anulada (la misma regla con que se consulta su ficha)."""
    if vinculo.birth_id is not None:
        return vinculo.birth.ranch_id == ranch_id
    if vinculo.profile_version_id is not None:
        return vinculo.profile_version.ranch_id == ranch_id
    if vinculo.formula_version_id is not None:
        return vinculo.formula_version.ranch_id == ranch_id
    return EstanciaAnimal.objects.filter(animal_id=vinculo.animal_id, ranch_id=ranch_id).exclude(status='ANNULLED').exists()


def _archivo_autorizado(actor, file_id):
    """Archivo que el actor puede consultar hoy. Uno ajeno responde igual que uno inexistente."""
    archivo = EvidenceFile.objects.filter(pk=file_id).first()
    proposito = PROPOSITOS.get(archivo.purpose) if archivo is not None else None
    if proposito is None:
        raise NotFound()
    vinculos = []
    if archivo.status == 'AVAILABLE':
        activos = archivo.links.filter(unlinked_at__isnull=True)
        if proposito.codigo in NUTRITION_PURPOSES:
            activos = activos.filter(purpose=proposito.codigo).select_related(proposito.destino)
        vinculos = list(activos)
    vinculado = bool(vinculos)
    if vinculado:
        if proposito.codigo == 'COMMERCIAL':
            from apps.commercial.services import visible_offers
            offers, _ = visible_offers(actor)
            if offers.filter(photos=archivo).exists():
                return archivo, True
        # Permiso actual, no el que hubo al cargar, sobre el rancho donde el registro quedó
        # respaldado; y el registro debe seguir perteneciendo a ese rancho.
        require_access(actor, archivo.ranch_id, proposito.consultar, section=proposito.seccion,
                       professional=proposito.codigo in NUTRITION_PURPOSES)
        if not any(_registro_en_el_rancho(vinculo, archivo.ranch_id) for vinculo in vinculos):
            raise NotFound()
    else:
        stage = getattr(archivo, 'import_birth_evidence', None) if archivo.status == 'AVAILABLE' else None
        if stage is not None:
            from apps.imports.birth_evidence import require_review_read
            require_review_read(actor, stage, archivo)
            return archivo, True
        # Sin vínculo durable no es evidencia de ningún registro: solo su autor ve la carga.
        if archivo.uploader_id != actor.pk:
            raise NotFound()
        require_access(actor, archivo.ranch_id, proposito.adjuntar, section=proposito.seccion,
                       professional=proposito.codigo in NUTRITION_PURPOSES)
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
