import re
import sys

from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response


class StrictPageNumberPagination(PageNumberPagination):
    page_query_param = 'page'
    page_size_query_param = 'page_size'
    page_size = 25
    max_page_size = 100

    def paginate_queryset(self, queryset, request, view=None):
        validators = getattr(view, 'query_param_validators', {})
        errors = {}
        values = {'page': 1, 'page_size': self.page_size}
        for name, entries in request.query_params.lists():
            try:
                if len(entries) != 1:
                    raise ValidationError('Parámetro repetido.', code='invalid_value')
                value = entries[0]
                if name in values:
                    values[name] = self.parse_number(name, value)
                elif name not in validators:
                    # Unknown names must not introduce synthetic field paths.
                    field = name if re.fullmatch(r'[A-Za-z0-9_-]+', name) else None
                    errors.setdefault(field, []).extend(
                        ValidationError('Parámetro desconocido.', code='invalid_value').detail
                    )
                elif not value:
                    raise ValidationError('Parámetro vacío.', code='invalid_format')
                else:
                    validators[name](value)
            except ValidationError as exc:
                errors.setdefault(name, []).extend(exc.detail)
        if errors:
            if None in errors:
                errors['non_field_errors'] = errors.pop(None)
            raise ValidationError(errors)
        self.page_number = values['page']
        self.requested_page_size = values['page_size']
        return super().paginate_queryset(queryset, request, view)

    def parse_number(self, name, value):
        if re.fullmatch(r'-?[0-9]+', value) is None:
            raise ValidationError('Se requiere un entero.', code='invalid_format')
        digits = value.lstrip('0')
        if value.startswith('-') or not digits:
            raise ValidationError('Se requiere un entero positivo.', code='out_of_range')
        limit = self.max_page_size if name == 'page_size' else sys.maxsize
        limit_text = str(limit)
        if (len(digits), digits) > (len(limit_text), limit_text):
            if name == 'page':
                return limit + 1
            raise ValidationError('Tamaño fuera de rango.', code='out_of_range')
        return int(digits)

    def get_page_number(self, request, paginator):
        return self.page_number

    def get_page_size(self, request):
        return self.requested_page_size

    def get_paginated_response(self, data):
        return Response({
            'success': True,
            'data': data,
            'meta': {
                'pagination': {
                    'page': self.page.number,
                    'page_size': self.page.paginator.per_page,
                    'total_items': self.page.paginator.count,
                    'total_pages': self.page.paginator.num_pages,
                    'has_next': self.page.has_next(),
                    'has_previous': self.page.has_previous(),
                },
            },
        })
