"""Almacén en memoria, solo para pruebas automatizadas.

``config/settings.py`` rechaza esta ruta en ``EVIDENCE_STORAGE_BACKEND``: únicamente puede
activarse con ``override_settings`` dentro de una prueba. Imita lo que el servicio necesita de
S3: escritura condicional que no sobrescribe, versión por objeto y fallos provocados.
"""
import hashlib
from threading import Lock
from urllib.parse import quote

from .backends import AlmacenEvidencias, AlmacenNoDisponible, ObjetoAlmacenado, ObjetoYaExiste

RUTA = 'apps.storage.almacen_memoria.AlmacenMemoria'


class AlmacenMemoria(AlmacenEvidencias):
    def borrar(self, key, version_id):
        with type(self).candado:
            stored = type(self).objetos.get(key)
            if stored is not None:
                if self._objeto(stored).version_id != version_id:
                    raise AlmacenNoDisponible('La versión cambió.')
                del type(self).objetos[key]

    objetos = {}
    #: Escrituras siguientes que fallarán como si S3 no respondiera.
    fallos_al_guardar = 0
    #: Con True, la escritura guarda los bytes pero la respuesta se pierde (falla después).
    perder_respuesta = False
    #: Con True, el bucket no tiene versionado: no hay ``version_id``.
    sin_versionado = False
    escrituras = 0
    enlaces = []
    #: S3 resuelve la escritura condicional de forma atómica; aquí lo hace este candado.
    candado = Lock()

    @classmethod
    def reiniciar(cls):
        cls.objetos = {}
        cls.fallos_al_guardar = 0
        cls.perder_respuesta = False
        cls.sin_versionado = False
        cls.escrituras = 0
        cls.enlaces = []

    def _objeto(self, guardado):
        return ObjetoAlmacenado(
            size_bytes=len(guardado['data']), sha256=hashlib.sha256(guardado['data']).hexdigest(),
            input_sha256=guardado['input_sha256'], version_id=guardado['version_id'],
        )

    def consultar(self, key):
        guardado = type(self).objetos.get(key)
        return None if guardado is None else self._objeto(guardado)

    def guardar(self, key, data, *, content_type, sha256, input_sha256):
        cls = type(self)
        with cls.candado:
            if cls.fallos_al_guardar > 0:
                cls.fallos_al_guardar -= 1
                raise AlmacenNoDisponible('fallo provocado')
            if key in cls.objetos:
                raise ObjetoYaExiste()
            if hashlib.sha256(data).hexdigest() != sha256:
                raise AlmacenNoDisponible('la huella no corresponde a los bytes')
            cls.escrituras += 1
            cls.objetos[key] = {
                'data': bytes(data), 'content_type': content_type, 'input_sha256': input_sha256,
                'version_id': '' if cls.sin_versionado else f'v{cls.escrituras}',
            }
            if cls.perder_respuesta:
                cls.perder_respuesta = False
                raise AlmacenNoDisponible('respuesta perdida')
            return self._objeto(cls.objetos[key])

    def enlace_temporal(self, key, version_id, *, content_type, ttl_seconds):
        if not version_id or key not in type(self).objetos:
            raise AlmacenNoDisponible('objeto sin versión fijada')
        type(self).enlaces.append({'key': key, 'version_id': version_id, 'ttl_seconds': ttl_seconds})
        return f'https://evidencias.invalid/{quote(key)}?versionId={quote(version_id)}&X-Amz-Expires={ttl_seconds}'
