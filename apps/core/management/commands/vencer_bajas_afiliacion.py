"""Tarea de operación del servidor de API-013: hace efectivas las bajas vencidas.

Una baja de afiliación surte efecto al confirmarla la asociación o, si no responde, al terminar
el quinto día hábil (REGLAS 2.4; DOC-002 §1.6.4). Este comando termina cada afiliación
WITHDRAWAL_PENDING cuyo plazo se cumplió, con ``ended_at`` igual a la fecha límite exacta,
congela su expediente y audita con el actor de sistema ``vencimiento_baja_afiliacion``.

Es idempotente y seguro con concurrencia: cada afiliación se termina en su propia transacción
con los mismos bloqueos que una confirmación; dos ejecuciones simultáneas (o una ejecución y
una confirmación por la API) producen una sola transición, un solo evento y un solo
expediente. Se programa fuera del servidor web (cron, tarea programada de Windows o
contenedor de una sola ejecución); no corre en hilos dentro de Gunicorn.
"""

from django.core.management.base import BaseCommand

from apps.associations.services import vencer_bajas_pendientes


class Command(BaseCommand):
    help = 'Hace efectivas las bajas de afiliación cuyo plazo de 5 días hábiles venció.'

    def handle(self, *args, **options):
        def al_empezar(total):
            self.stdout.write(f'Bajas vencidas por revisar: {total}.')
            self.stdout.flush()

        resultado = vencer_bajas_pendientes(al_empezar=al_empezar)
        self.stdout.write(
            f"Bajas vencidas revisadas: {resultado['revisadas']}; terminadas por esta ejecución: "
            f"{resultado['terminadas']}."
        )
