"""Wait briefly for the Compose PostgreSQL service before starting Django."""
import os
import socket
import sys
import time


def main():
    host = os.environ.get("DB_HOST", "127.0.0.1")
    port = int(os.environ.get("DB_PORT", "5432"))
    wait_seconds = int(os.environ.get("DB_WAIT_SECONDS", "60"))
    deadline = time.monotonic() + wait_seconds
    last_error = None
    print(f"Esperando PostgreSQL en {host}:{port} (hasta {wait_seconds} s)...", flush=True)

    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=3):
                print(f"PostgreSQL disponible en {host}:{port}.", flush=True)
                return 0
        except OSError as error:
            last_error = error
            time.sleep(1)

    print(
        f"No se pudo resolver o conectar PostgreSQL en {host}:{port} "
        f"después de {wait_seconds} s: {last_error}",
        file=sys.stderr,
        flush=True,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
