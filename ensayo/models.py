from django.db import models


class AltaCanario(models.Model):
    """CANARIO (defecto sembrado a propósito). Tabla SIN restricción de unicidad en `clave`.

    La ruta ``canario/alta-unica/`` intenta que cada clave sea única usando solo un
    ``threading.Lock`` del proceso. Entre procesos de Gunicorn eso no protege: el ensayo
    exige observar claves duplicadas para demostrar que detecta la falta de integridad
    central. Nunca imites este patrón en el producto.
    """

    clave = models.CharField(max_length=64)
    pid = models.PositiveIntegerField()
    hilo = models.CharField(max_length=32)
    creada = models.DateTimeField(auto_now_add=True)


class CodigoEnsayo(models.Model):
    """Buzón de ENSAYO de la entrega de códigos (``ensayo.entrega.EntregaEnsayo``).

    Solo existe en la base ``*_ensayo`` que crea y borra el conductor. Guarda el código que
    generó ``apps.accounts.services`` para el destino declarado (ficticio) y lo hace dentro de la
    misma transacción del desafío: si el desafío se revierte, el código también. El conductor
    lo lee por ``/api/ensayo/verificacion/``. No es un atajo: el código lo genera el servicio
    real con ``secrets`` y la confirmación usa la ruta real del producto.
    """

    canal = models.CharField(max_length=10)
    destino = models.CharField(max_length=254)
    codigo = models.CharField(max_length=6)
    pid = models.PositiveIntegerField()
    creado = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['canal', 'destino', 'id'], name='codigo_ensayo_destino_idx')]
