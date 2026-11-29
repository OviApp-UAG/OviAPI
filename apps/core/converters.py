"""Convertidores de ruta compartidos por los módulos de dominio."""

import uuid

from django.urls import register_converter


class UUID4Converter:
    """UUID v4 de DOC-002 §1.6.1/§1.6.2.B: 36 caracteres con guiones, versión 4 y variante
    estándar; mayúsculas o minúsculas. Lo demás no coincide con la ruta y termina en 404."""

    regex = r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}'

    def to_python(self, value):
        return uuid.UUID(value)

    def to_url(self, value):
        return str(value)


register_converter(UUID4Converter, 'uuid4')
