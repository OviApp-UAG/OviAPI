AUTH_PREFIX = '/api/v1/auth/'


class AuthNoStoreMiddleware:
    """Toda respuesta bajo /api/v1/auth/ lleva ``Cache-Control: no-store`` (ADR-004).

    Va antes de ``apps.core.exceptions.APIErrorMiddleware`` en ``MIDDLEWARE`` para
    cubrir también los 404 de ruta, los 400 de middleware y los 500 que aquel
    convierte al formato común.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path_info.startswith(AUTH_PREFIX):
            response['Cache-Control'] = 'no-store'
        return response
