"""Origen del cliente para los límites de frecuencia.

- ``TRUSTED_PROXY_COUNT = 0`` (omisión): solo ``REMOTE_ADDR``.
- ``TRUSTED_PROXY_COUNT = N``: hay exactamente N proxies propios delante de la
  API; se toma la dirección N-ésima contando desde la derecha de
  ``X-Forwarded-For`` (la que escribió el proxy más externo). Si el encabezado
  falta, está mal formado o tiene menos de N saltos, se usa ``REMOTE_ADDR``:
  un cliente no puede elegir su origen escribiendo el encabezado.
- IPv6 se agrupa por prefijo /64 (una sola conexión doméstica suele recibir un
  /64 completo); IPv4 se usa completa.
"""

import ipaddress

from django.conf import settings


def _parse_ip(value):
    try:
        return ipaddress.ip_address((value or '').strip())
    except ValueError:
        return None


def client_ip(request):
    remote = _parse_ip(request.META.get('REMOTE_ADDR'))
    count = getattr(settings, 'TRUSTED_PROXY_COUNT', 0)
    if count > 0:
        header = request.META.get('HTTP_X_FORWARDED_FOR', '')
        hops = [hop.strip() for hop in header.split(',')] if header else []
        if len(hops) >= count:
            candidate = _parse_ip(hops[-count])
            if candidate is not None and all(_parse_ip(hop) is not None for hop in hops[-count:]):
                return candidate
    return remote


def origin_key(request):
    """Texto estable del origen: IPv4 completa o red IPv6 /64."""
    address = client_ip(request)
    if address is None:
        return 'desconocido'
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.version == 6:
        return str(ipaddress.ip_network(f'{address}/64', strict=False))
    return str(address)
