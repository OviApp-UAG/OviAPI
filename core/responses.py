from uuid import uuid4

from rest_framework.renderers import JSONRenderer


def request_id_for(request):
    request = getattr(request, '_request', request)
    if request is None:
        return str(uuid4())
    if not hasattr(request, 'ovi_request_id'):
        request.ovi_request_id = str(uuid4())
    return request.ovi_request_id


class APIJSONRenderer(JSONRenderer):
    def render(self, data, accepted_media_type=None, renderer_context=None):
        context = renderer_context or {}
        response = context.get('response')
        request = context.get('request')
        if response is not None and request is not None:
            status = response.status_code
            if status in (204, 205, 304) or request.method == 'HEAD':
                return b''
            if 200 <= status < 300:
                if (
                    isinstance(data, dict)
                    and data.get('success') is True
                    and 'data' in data
                    and 'error' not in data
                    and isinstance(data.get('meta'), dict)
                ):
                    data = {
                        **data,
                        'meta': {**data['meta'], 'request_id': request_id_for(request)},
                    }
                else:
                    data = {
                        'success': True,
                        'data': data,
                        'meta': {'request_id': request_id_for(request)},
                    }
        return super().render(data, accepted_media_type, context)
