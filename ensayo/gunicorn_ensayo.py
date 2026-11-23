"""Ganchos de Gunicorn para el ensayo de concurrencia. Solo los usa tools/ensayo_concurrencia.py.

No fija clase de worker, procesos ni hilos: esos valores van en la línea de comandos para
que el comando efectivo registrado en la evidencia sea el que realmente se ejecutó.
"""


def post_worker_init(worker):
    try:
        from ensayo import servidor_info

        servidor_info.registrar_gunicorn(worker)
    except Exception as exc:  # El registro nunca debe impedir que el worker atienda.
        worker.log.warning('No se pudo registrar la configuración efectiva del ensayo: %r', exc)
