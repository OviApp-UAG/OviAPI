"""Validación del contenido real de una imagen y reescritura sin metadatos (ADR-006, REGLAS 6.2).

El nombre y el ``Content-Type`` que declara el cliente no se usan: el tipo sale de los bytes
y de que la biblioteca de procesamiento (Pillow) pueda decodificarlos por completo. La imagen
se vuelve a escribir en su mismo formato con los píxeles ya orientados y sin EXIF, XMP,
comentarios ni ubicación; por eso la huella del objeto almacenado puede diferir de la
recibida.
"""
import hashlib
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageOps, JpegImagePlugin

#: 5 MB con MB = 1,000,000 bytes (ADR-006, «Tipos y límites»). El límite es inclusivo y se
#: aplica a los bytes recibidos.
MAX_IMAGE_BYTES = 5_000_000

#: Formatos que este flujo acepta y el tipo con que se guardan. Pillow informa «MPO» para un
#: JPEG de varias tomas (lo abre su decodificador de JPEG): se conserva la imagen principal.
FORMATOS = {'JPEG': 'image/jpeg', 'MPO': 'image/jpeg', 'PNG': 'image/png', 'WEBP': 'image/webp'}
#: Únicos decodificadores que Pillow puede usar aquí, sea cual sea el contenido.
DECODIFICADORES = ['JPEG', 'PNG', 'WEBP']
#: Datos de ``Image.info`` que se conservan al reescribir: perfil de color y transparencia.
INFO_PERMITIDA = ('icc_profile', 'transparency')

HASH_MISMATCH = 'HASH_MISMATCH'
UNSUPPORTED_TYPE = 'UNSUPPORTED_TYPE'
UNREADABLE_CONTENT = 'UNREADABLE_CONTENT'
EXCESSIVE_DIMENSIONS = 'EXCESSIVE_DIMENSIONS'


class ImagenRechazada(Exception):
    """El contenido no se admite. ``motivo`` es uno de los códigos de este módulo."""

    def __init__(self, motivo):
        super().__init__(motivo)
        self.motivo = motivo


@dataclass(frozen=True)
class ImagenProcesada:
    content_type: str
    data: bytes
    sha256: str


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def detectar_formato(data):
    """Formato según la firma de los primeros bytes, o ``None`` si no es un tipo admitido."""
    if data[:3] == b'\xff\xd8\xff':
        return 'JPEG'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'PNG'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'WEBP'
    return None


def _abrir(data):
    imagen = Image.open(BytesIO(data), formats=DECODIFICADORES)
    if imagen.format not in FORMATOS:
        raise ImagenRechazada(UNSUPPORTED_TYPE)
    # Límite de la biblioteca contra imágenes descomprimidas excesivas, aplicado de forma
    # explícita: Pillow solo advierte entre una y dos veces el límite, y convertir esa
    # advertencia en error con ``warnings`` no es seguro entre hilos.
    limite = Image.MAX_IMAGE_PIXELS
    if limite is not None and imagen.size[0] * imagen.size[1] > limite:
        raise ImagenRechazada(EXCESSIVE_DIMENSIONS)
    return imagen


def _decodificar(data):
    """Imagen principal decodificada por completo, orientada y sin metadatos, y su formato."""
    # verify() detecta archivos truncados o corruptos sin decodificar todo, pero deja la
    # imagen inutilizable: se abre otra vez para la decodificación completa.
    with _abrir(data) as revision:
        revision.verify()
    with _abrir(data) as imagen:
        formato = 'JPEG' if imagen.format == 'MPO' else imagen.format
        imagen.seek(0)  # Imagen principal: no se conservan cuadros adicionales.
        imagen.load()
        opciones = {}
        if formato == 'JPEG':
            # Mismas tablas de cuantización y submuestreo del original: reescribir no infla
            # el archivo ni degrada de más una foto ya comprimida.
            tablas = getattr(imagen, 'quantization', None)
            muestreo = JpegImagePlugin.get_sampling(imagen)
            if tablas:
                opciones['qtables'] = tablas
                if muestreo in (0, 1, 2):
                    opciones['subsampling'] = muestreo
            else:
                opciones['quality'] = 90
        limpia = ImageOps.exif_transpose(imagen).copy()
        limpia.info = {k: v for k, v in imagen.info.items() if k in INFO_PERMITIDA}
    return formato, limpia, opciones


def _escribir(formato, limpia, opciones):
    salida = BytesIO()
    perfil = limpia.info.get('icc_profile')
    if formato == 'JPEG':
        if limpia.mode not in ('L', 'RGB', 'CMYK'):
            limpia = limpia.convert('RGB')
        try:
            limpia.save(salida, 'JPEG', optimize=True, exif=b'', icc_profile=perfil, **opciones)
        except (OSError, ValueError, TypeError):
            if 'qtables' not in opciones:
                raise
            # Tablas que el codificador no acepta: un fallo que se repetiría en cada reintento.
            # Se reescribe con calidad fija en lugar de dejar la carga sin salida.
            salida = BytesIO()
            limpia.save(salida, 'JPEG', optimize=True, exif=b'', icc_profile=perfil, quality=90)
    elif formato == 'PNG':
        limpia.save(salida, 'PNG', icc_profile=perfil)
    else:
        limpia.save(salida, 'WEBP', quality=90, method=4, exif=b'', xmp=b'', icc_profile=perfil or b'')
    return salida.getvalue()


def procesar_imagen(data):
    """Comprueba que ``data`` sea un JPEG, PNG o WebP legible y lo reescribe sin metadatos.

    Lanza ``ImagenRechazada`` con ``UNSUPPORTED_TYPE`` si los bytes no son de un tipo admitido,
    con ``UNREADABLE_CONTENT`` si lo aparentan pero no pueden decodificarse y con
    ``EXCESSIVE_DIMENSIONS`` si superan el límite de píxeles de Pillow, que no se desactiva.

    Solo un fallo al **decodificar** es un rechazo del contenido. La falta de memoria y
    cualquier error al volver a escribir son fallos del servidor: se propagan sin rechazar
    el archivo, para que la misma carga pueda reintentarse.
    """
    if detectar_formato(data) is None:
        raise ImagenRechazada(UNSUPPORTED_TYPE)
    try:
        formato, limpia, opciones = _decodificar(data)
    except (ImagenRechazada, MemoryError):
        raise
    except Image.DecompressionBombError as exc:
        raise ImagenRechazada(EXCESSIVE_DIMENSIONS) from exc
    except Exception as exc:  # Pillow lanza tipos distintos según el formato y el daño.
        raise ImagenRechazada(UNREADABLE_CONTENT) from exc
    contenido = _escribir(formato, limpia, opciones)
    return ImagenProcesada(FORMATOS[formato], contenido, sha256_hex(contenido))
