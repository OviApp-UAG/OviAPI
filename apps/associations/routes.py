"""Nombres de las rutas de API-013 en el espacio de nombres v1.

Módulo sin dependencias: lo importa la autenticación de ensayo, que DRF carga mientras importa
sus propias vistas, así que no puede depender de ``apps.associations.urls`` ni de modelos.
"""

RUTAS_AFILIACION = frozenset({
    'ranch-affiliations', 'ranch-affiliation-withdraw', 'association-ranches', 'association-affiliation-requests',
    'association-affiliation-request-resolve', 'association-affiliation-request-confirm-withdrawal',
    'association-archive',
})
