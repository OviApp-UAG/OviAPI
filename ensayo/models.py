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
