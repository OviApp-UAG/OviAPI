from django.http import JsonResponse
from rest_framework.exceptions import ValidationError
from rest_framework.views import exception_handler

ERRORS = {
    400: ('bad_request', 'La solicitud no es válida.'),
    401: ('not_authenticated', 'Se requiere autenticación válida.'),
    403: ('permission_denied', 'No tienes permiso para realizar esta acción.'),
    404: ('not_found', 'No se encontró el recurso solicitado.'),
    405: ('method_not_allowed', 'El método HTTP no está permitido.'),
    500: ('server_error', 'Ocurrió un error interno.'),
}


def error_payload(status_code, details=None):
    code, message = ERRORS.get(status_code, ('request_error', 'La solicitud falló.'))
    return {'code': code, 'message': message, 'details': details}


def api_exception_handler(exc, context):
    response = exception_handler(exc, context)
    if response is not None:
        details = response.data if isinstance(exc, ValidationError) else None
        response.data = error_payload(response.status_code, details)
    return response


class APIErrorMiddleware:
    """Normaliza los errores generados por Django antes o fuera de DRF."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if (
            request.path_info.startswith('/api/')
            and response.status_code in ERRORS
            and not getattr(response, 'exception', False)
        ):
            error = JsonResponse(
                error_payload(response.status_code),
                status=response.status_code,
                headers={
                    name: value
                    for name, value in response.headers.items()
                    if name.lower() not in {'content-type', 'content-length'}
                },
            )
            error.cookies = response.cookies
            return error
        return response
