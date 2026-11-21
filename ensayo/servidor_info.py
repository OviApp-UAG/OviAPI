"""Configuración efectiva del servidor que atiende este proceso.

La registra una sola vez, antes de atender peticiones, el gancho ``post_worker_init`` de
Gunicorn (``ensayo/gunicorn_ensayo.py``) o el servidor de hilos del ensayo. Es un dato del
proceso que no cambia después; no contiene estado de ninguna petición.
"""

import os

INFO = {'tipo': 'desconocido', 'registrado_por': None}


def registrar_gunicorn(worker):
    cfg = worker.cfg
    INFO.clear()
    INFO.update({
        'tipo': 'gunicorn',
        'registrado_por': 'post_worker_init',
        'clase_worker': str(getattr(cfg, 'worker_class_str', '')),
        'clase_worker_objeto': type(worker).__module__ + '.' + type(worker).__name__,
        'procesos_configurados': int(cfg.workers),
        'hilos_configurados': int(cfg.threads),
        'pid_worker': os.getpid(),
        'pid_maestro': os.getppid(),
    })


def registrar_hilos(puerto):
    INFO.clear()
    INFO.update({
        'tipo': 'hilos',
        'registrado_por': 'ensayo.servidor_hilos',
        'clase_worker': 'wsgiref + socketserver.ThreadingMixIn (un hilo por conexión)',
        'procesos_configurados': 1,
        'hilos_configurados': None,
        'pid_worker': os.getpid(),
        'puerto': puerto,
    })
