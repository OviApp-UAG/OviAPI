import logging

from django.http import JsonResponse
from rest_framework import exceptions
from rest_framework.settings import api_settings
from rest_framework.views import exception_handler

from .responses import request_id_for

logger = logging.getLogger(__name__)

ERRORS = {
    'VALIDATION_ERROR': (400, 'Corrige los datos indicados.'),
    'INVALID_REQUEST': (400, 'No se pudo interpretar la solicitud.'),
    'AUTHENTICATION_REQUIRED': (401, 'Se requieren credenciales válidas.'),
    'PERMISSION_DENIED': (403, 'No tienes permiso para realizar esta acción.'),
    'GLOBAL_SUSPENSION_REQUIRES_SUPPORT': (403, 'La entrega requiere intervención de soporte.'),
    'NOT_FOUND': (404, 'No se encontró el recurso solicitado.'),
    'METHOD_NOT_ALLOWED': (405, 'El método HTTP no está permitido.'),
    'CONFLICT': (409, 'La solicitud no se pudo completar por un conflicto.'),
    'VERSION_CONFLICT': (409, 'El registro cambió. Revisa su versión actual.'),
    'STATE_CONFLICT': (409, 'El estado actual impide la operación.'),
    'ANIMAL_FOLIO_CONFLICT': (409, 'El folio ya está registrado en este rancho.'),
    'IDEMPOTENCY_CONFLICT': (409, 'Esta operación ya fue recibida con otro contenido.'),
    'PAYLOAD_TOO_LARGE': (413, 'La carga supera el tamaño permitido.'),
    'UNSUPPORTED_MEDIA_TYPE': (415, 'El formato del contenido no está admitido.'),
    'RATE_LIMITED': (429, 'Se excedió el límite de solicitudes.'),
    'INTERNAL_ERROR': (500, 'Ocurrió un error interno.'),
    'SERVICE_UNAVAILABLE': (503, 'El servicio no está disponible temporalmente.'),
}
DEFAULT_CODES = {
    status: code for code, (status, _) in ERRORS.items() if status not in (400, 409)
}
DEFAULT_CODES[400] = 'INVALID_REQUEST'
DEFAULT_CODES[403] = 'PERMISSION_DENIED'
# A bare 409 does not identify a business rule.
DEFAULT_CODES[409] = 'CONFLICT'

ISSUES = {
    'REQUIRED': 'Este dato es obligatorio.',
    'INVALID_FORMAT': 'El formato o tipo del dato es incorrecto.',
    'OUT_OF_RANGE': 'El dato está fuera de los límites permitidos.',
    'INVALID_VALUE': 'El valor no está permitido.',
    'UNSAFE_WORKBOOK': 'El libro contiene contenido no admitido.',
    'ALREADY_EXISTS': 'El valor ya existe.',
}
ISSUE_CODES = {
    'required': 'REQUIRED',
    'blank': 'REQUIRED',
    'invalid_format': 'INVALID_FORMAT',
    'null': 'INVALID_FORMAT',
    'incorrect_type': 'INVALID_FORMAT',
    'not_a_list': 'INVALID_FORMAT',
    'out_of_range': 'OUT_OF_RANGE',
    'min_value': 'OUT_OF_RANGE',
    'max_value': 'OUT_OF_RANGE',
    'min_length': 'OUT_OF_RANGE',
    'max_length': 'OUT_OF_RANGE',
    'unique': 'ALREADY_EXISTS',
    'unsafe_workbook': 'UNSAFE_WORKBOOK',
}


class VersionConflict(exceptions.APIException):
    status_code = 409
    default_code = 'VERSION_CONFLICT'


class StateConflict(exceptions.APIException):
    status_code = 409
    default_code = 'STATE_CONFLICT'


class AnimalFolioConflict(exceptions.APIException):
    default_code = 'ANIMAL_FOLIO_CONFLICT'
    status_code, default_detail = ERRORS[default_code]


class IdempotencyConflict(exceptions.APIException):
    default_code = 'IDEMPOTENCY_CONFLICT'
    status_code, default_detail = ERRORS[default_code]


class ServiceUnavailable(exceptions.APIException):
    status_code = 503
    default_code = 'SERVICE_UNAVAILABLE'

    def __init__(self, wait=None):
        self.wait = wait
        super().__init__()


class GlobalSuspensionRequiresSupport(exceptions.APIException):
    status_code = 403
    default_code = 'GLOBAL_SUSPENSION_REQUIRES_SUPPORT'
    default_detail = 'La entrega requiere intervención de soporte.'


def validation_issues(detail, field=None):
    if isinstance(detail, dict):
        for name, child in detail.items():
            if name == api_settings.NON_FIELD_ERRORS_KEY:
                path = field
            elif isinstance(name, int):
                path = f'{field or ""}[{name}]'
            else:
                path = f'{field}.{name}' if field else name
            yield from validation_issues(child, path)
    elif isinstance(detail, list):
        for index, child in enumerate(detail):
            path = f'{field or ""}[{index}]' if isinstance(child, (dict, list)) else field
            yield from validation_issues(child, path)
    else:
        code = ISSUE_CODES.get(getattr(detail, 'code', None), 'INVALID_VALUE')
        yield {'field': field, 'code': code, 'message': ISSUES[code]}


def error_payload(request, code, details=None):
    return {
        'success': False,
        'error': {'code': code, 'message': ERRORS[code][1], 'details': details or []},
        'meta': {'request_id': request_id_for(request)},
    }


def api_exception_handler(exc, context):
    response = exception_handler(exc, context)
    if response is None:
        return None

    request = context.get('request')
    raw_request = getattr(request, '_request', request)
    details = None
    if isinstance(exc, exceptions.ValidationError):
        code = 'VALIDATION_ERROR'
        details = list(validation_issues(exc.detail))
    elif isinstance(exc, AnimalFolioConflict):
        code = AnimalFolioConflict.default_code
        details = [{'field': 'folio', 'code': 'ALREADY_EXISTS', 'message': 'Elige otro folio.'}]
    elif isinstance(exc, IdempotencyConflict):
        code = IdempotencyConflict.default_code
    elif isinstance(exc, (VersionConflict, StateConflict, ServiceUnavailable)):
        code = exc.default_code
    elif isinstance(exc, GlobalSuspensionRequiresSupport):
        code = GlobalSuspensionRequiresSupport.default_code
    else:
        code = DEFAULT_CODES.get(response.status_code)

    if code:
        if code == 'INTERNAL_ERROR':
            logger.error(
                'Error interno de API request_id=%s', request_id_for(raw_request),
                exc_info=(type(exc), exc, exc.__traceback__),
            )
        response.data = error_payload(raw_request, code, details)
        response._ovi_normalized_error = True
    else:
        # Do not serialize exception details for statuses outside the catalog.
        response.data = {'detail': 'La solicitud no se pudo completar.'}
    return response


class APIErrorMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path_info.startswith('/api/'):
            return self.get_response(request)

        request_id = request_id_for(request)
        response = self.get_response(request)
        code = DEFAULT_CODES.get(response.status_code)
        if code and not getattr(response, '_ovi_normalized_error', False):
            if code == 'INTERNAL_ERROR':
                logger.error('Error interno de API request_id=%s', request_id, exc_info=getattr(
                    request, 'ovi_internal_exception', None,
                ))
            original = response
            response = JsonResponse(
                error_payload(request, code),
                status=original.status_code,
                headers={
                    name: value for name, value in original.headers.items()
                    if name.lower() not in {'content-type', 'content-length'}
                },
            )
            response.cookies = original.cookies
            response._resource_closers.extend(original._resource_closers)

        response['X-Request-ID'] = request_id
        if request.method == 'HEAD' and not response.streaming:
            response.content = b''
        return response

    def process_exception(self, request, exc):
        if request.path_info.startswith('/api/'):
            request.ovi_internal_exception = (type(exc), exc, exc.__traceback__)
