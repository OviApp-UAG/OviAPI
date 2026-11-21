"""Servidor WSGI multihilo de UN SOLO PROCESO para validar la lógica del ensayo en cualquier sistema.

NO acredita Gunicorn gthread ni varios procesos: usa ``wsgiref`` con
``socketserver.ThreadingMixIn`` (un hilo por conexión, creado por la biblioteca estándar del
servidor, no por la aplicación). Uso: ``python -m ensayo.servidor_hilos --puerto N``.
"""

import argparse
import os
import sys
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server


class ServidorHilos(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    request_queue_size = 128


class ManejadorSilencioso(WSGIRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - firma de la biblioteca estándar
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description='Servidor de hilos del ensayo (un proceso).')
    parser.add_argument('--puerto', type=int, required=True)
    args = parser.parse_args(argv)

    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings_ensayo')
    from django.core.wsgi import get_wsgi_application

    aplicacion = get_wsgi_application()
    from ensayo import servidor_info

    servidor_info.registrar_hilos(args.puerto)
    with make_server('127.0.0.1', args.puerto, aplicacion, server_class=ServidorHilos,
                     handler_class=ManejadorSilencioso) as servidor:
        print(f'Servidor de hilos del ensayo en 127.0.0.1:{args.puerto} (pid {os.getpid()})', flush=True)
        try:
            servidor.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
