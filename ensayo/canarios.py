"""CANARIOS: DEFECTOS SEMBRADOS A PROPÓSITO. NO COPIAR ESTE CÓDIGO AL PRODUCTO.

Estas rutas son deliberadamente inseguras para demostrar que el ensayo de concurrencia SÍ
detecta los fallos que busca. El conductor exige que fallen; si no lo hacen, informa que el
ensayo perdió capacidad de detección.

(a) ``CanarioIdentidadGlobalView``: guarda la cuenta de la petición en una variable global
    del módulo. Con dos hilos del mismo proceso atendiendo a A y B a la vez, una respuesta
    devuelve la cuenta de la otra petición.
(b) ``CanarioAltaUnicaView``: «alta única» protegida solo con un ``threading.Lock`` del
    proceso y una consulta previa, sin restricción en base (``ensayo.models.AltaCanario``).
    Dentro de un proceso el candado serializa; entre dos procesos de Gunicorn no protege y
    aparecen claves duplicadas. Un candado en memoria no sustituye la integridad central.
"""

import os
import threading
import time

from rest_framework.response import Response

from .views import VistaEnsayo, pausa_de, respuesta_error

# DEFECTO SEMBRADO (a): estado mutable global compartido entre hilos.
_CUENTA_GLOBAL = None

# DEFECTO SEMBRADO (b): candado local de un proceso usado como si fuera integridad central.
_CANDADO_LOCAL = threading.Lock()


class CanarioIdentidadGlobalView(VistaEnsayo):
    def get(self, request):
        global _CUENTA_GLOBAL
        pausa = pausa_de(request.query_params.get('pausa_ms'))
        _CUENTA_GLOBAL = request.user.username
        time.sleep(pausa)
        return Response({
            'canario': 'identidad_global',
            'marca': request.query_params.get('marca', '')[:64],
            'cuenta': _CUENTA_GLOBAL,
            'pid': os.getpid(),
            'hilo': threading.get_ident(),
        })


class CanarioAltaUnicaView(VistaEnsayo):
    def post(self, request):
        from .models import AltaCanario  # Solo existe con la app instalada (settings_ensayo).

        datos = request.data if isinstance(request.data, dict) else {}
        clave = str(datos.get('clave', ''))[:64]
        if not clave:
            return respuesta_error(request, 400, 'VALIDATION_ERROR', [
                {'field': 'clave', 'code': 'REQUIRED', 'message': 'Este dato es obligatorio.'},
            ])
        pausa = pausa_de(datos.get('pausa_ms'))
        with _CANDADO_LOCAL:
            if AltaCanario.objects.filter(clave=clave).exists():
                return respuesta_error(request, 409, 'CONFLICT')
            time.sleep(pausa)
            AltaCanario.objects.create(clave=clave, pid=os.getpid(), hilo=str(threading.get_ident()))
        return Response({'canario': 'alta_unica', 'clave': clave, 'pid': os.getpid()}, status=201)
