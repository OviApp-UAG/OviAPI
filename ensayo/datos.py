"""Identidades fijas de la base sintética del ensayo de concurrencia.

Sin dependencias de Django: el conductor (``tools/ensayo_concurrencia.py``) las importa
para construir peticiones. Siguen las convenciones de OviDocs ACEPTACION §11.4.1:
``U(n)`` es ``00000000-0000-4000-8000-`` seguido de ``n`` con 12 dígitos.

Ranchos, cuentas y animales son ficticios. Las cuentas no tienen contraseña utilizable
y solo existen en la base ``*_ensayo`` creada y borrada por el conductor.
"""


def U(n):
    return f'00000000-0000-4000-8000-{n:012d}'


RANCHO_A = U(1)
RANCHO_B = U(2)

# Cuentas sintéticas (usuario Django -> datos). El encabezado de ensayo usa el usuario.
CUENTA_A = 'qa-ensayo-us-a'
CUENTA_W = 'qa-ensayo-us-w'
CUENTA_B = 'qa-ensayo-us-b'
CUENTAS = {
    CUENTA_A: {'nombre': 'Dueña QA A (ficticia)', 'correo': 'qa-101@example.invalid', 'rancho': RANCHO_A, 'perfil': 'OWNER'},
    CUENTA_W: {'nombre': 'Trabajadora QA A (ficticia)', 'correo': 'qa-104@example.invalid', 'rancho': RANCHO_A, 'perfil': 'WORKER'},
    CUENTA_B: {'nombre': 'Dueño QA B (ficticio)', 'correo': 'qa-102@example.invalid', 'rancho': RANCHO_B, 'perfil': 'OWNER'},
}

# Madre de D4-PARTO (A-06): U(6001), estancia U(16001), folio QA-MADRE-001.
MADRE_IDEMPOTENCIA_A = U(6001)
OPERACION_A06 = U(6005)
DISPOSITIVO_A06 = U(6099)
CRIAS_A06 = (
    {'client_ref': U(6006), 'folio': 'QA-CRIA-001', 'sex': 'FEMALE', 'birth_weight': '3.50'},
    {'client_ref': U(6007), 'folio': 'QA-CRIA-002', 'sex': 'MALE', 'birth_weight': '3.80'},
)

# Animales adicionales propios del ensayo (rango 7000+), uno por comprobación.
MADRE_ROLLBACK_A = U(7001)
ANIMAL_VERSION_A = U(7002)
MADRES_UNICIDAD_A = tuple(U(7011 + i) for i in range(8))
MADRE_IDEMPOTENCIA_B = U(7101)
MADRE_UNICIDAD_B = U(7102)

ANIMALES = (
    # (id, rancho, folio)
    (MADRE_IDEMPOTENCIA_A, RANCHO_A, 'QA-MADRE-001'),
    (MADRE_ROLLBACK_A, RANCHO_A, 'ENS-A-001'),
    (ANIMAL_VERSION_A, RANCHO_A, 'ENS-A-002'),
    *((madre, RANCHO_A, f'ENS-A-{11 + i:03d}') for i, madre in enumerate(MADRES_UNICIDAD_A)),
    (MADRE_IDEMPOTENCIA_B, RANCHO_B, 'ENS-B-001'),
    (MADRE_UNICIDAD_B, RANCHO_B, 'ENS-B-002'),
)


def estancia_de(animal_id):
    """Estancia U(10000+n) del animal U(n), como en §11.4.1."""
    return U(10000 + int(animal_id.rsplit('-', 1)[1]))


# --- API-005: registro y verificación de contactos -------------------------------------
#
# Valores de configuración que el conductor fija en el entorno de los procesos del ensayo
# (nunca se toman del .env de quien desarrolla). La versión del aviso es propia del ensayo y
# no usa el prefijo de desarrollo «dev-», que la configuración rechaza con DEBUG falso.
AVISO_ENSAYO = 'ensayo-aviso-qa-1'
LIMITE_REGISTRO_HORA = 5
ENTREGA_ENSAYO = 'ensayo.entrega.EntregaEnsayo'
PROXIES_CONFIANZA = 1


def telefono(n):
    """Teléfono ficticio con formato válido para ``phonenumbers``: +52 33 1200 NNNN."""
    return f'+52331200{n:04d}'


def correo(etiqueta):
    """Correo ficticio en el dominio reservado ``example.invalid`` (RFC 2606/6761)."""
    return f'{etiqueta}@example.invalid'


def _cuenta_vf(n, telefono_n=None):
    return f'qa-ensayo-vf-{n:02d}', {
        'nombre': f'Persona QA verificación {n:02d} (ficticia)',
        'telefono': telefono(telefono_n if telefono_n is not None else n),
        'correo': correo(f'qa-vf-{n:02d}'),
    }


# Cuentas sintéticas con teléfono y correo declarados (sin verificar) para las rutas reales de
# verificación. Cada comprobación usa las suyas, con destinos propios, para no contaminar a las
# demás con los límites por cuenta, origen y destino.
VF_INTERVALO = 'qa-ensayo-vf-01'
VF_DESTINO = tuple(f'qa-ensayo-vf-{n:02d}' for n in range(10, 18))  # mismo teléfono: telefono(10)
VF_ORIGEN = tuple(f'qa-ensayo-vf-{n:02d}' for n in range(20, 28))   # un teléfono cada una
VF_CONFIRMA = 'qa-ensayo-vf-30'
VF_INTENTOS = 'qa-ensayo-vf-40'                                     # usa el canal de correo
VF_RECICLADO = ('qa-ensayo-vf-50', 'qa-ensayo-vf-51')                # mismo teléfono: telefono(50)

CUENTAS_VERIFICACION = dict([
    _cuenta_vf(1),
    *(_cuenta_vf(int(u[-2:]), 10) for u in VF_DESTINO),
    *(_cuenta_vf(int(u[-2:])) for u in VF_ORIGEN),
    _cuenta_vf(30),
    _cuenta_vf(40),
    *(_cuenta_vf(int(u[-2:]), 50) for u in VF_RECICLADO),
])

# --- API-021: parto y crías por la ruta del producto ------------------------------------
#
# Rancho, cuenta y madres propios de estas comprobaciones: la ruta real exige permisos en el
# vínculo, responsable identificado y catálogo central, que la base común no trae. La cuenta
# entra a las rutas reales de partos y reservas por el encabezado de ensayo
# (ensayo.autenticacion.AutenticacionEnsayoPartos), nunca otra.
RANCHO_PARTOS = U(9)
CUENTA_P = 'qa-ensayo-us-p'
CUENTAS_PARTOS = {
    CUENTA_P: {'nombre': 'Dueña QA P (ficticia)', 'correo': 'qa-109@example.invalid',
               'public_id': U(9100), 'dispositivo': U(9099)},
}
CATALOGO_PARTOS = (('BREED', 'PELIBUEY'), ('COLOR', 'BLANCO'))
MADRE_PARTO_REINTENTOS = U(9001)
MADRE_PARTO_ROLLBACK = U(9002)
MADRE_PARTO_DUPLICADO = U(9003)
ANIMALES_PARTOS = (
    (MADRE_PARTO_REINTENTOS, 'ENS-P-001'),
    (MADRE_PARTO_ROLLBACK, 'ENS-P-002'),
    (MADRE_PARTO_DUPLICADO, 'ENS-P-003'),
)
OPERACION_PARTO_REINTENTOS = U(9005)
CRIAS_PARTO_REINTENTOS = (
    {'client_ref': U(9006), 'folio': 'ENS-PC-001', 'sexo': 'FEMALE', 'peso_nacimiento_kg': 3.5},
    {'client_ref': U(9007), 'folio': 'ENS-PC-002', 'sexo': 'MALE', 'peso_nacimiento_kg': 3.8},
)
# --- API-013: afiliación, compartición y baja institucional ----------------------------
#
# Dos asociaciones ficticias con un administrador cada una y una dueña de varios ranchos
# propios del ensayo. Las rutas reales de afiliación aceptan estas cuentas por el encabezado de
# ensayo (ensayo.autenticacion.AutenticacionEnsayoAfiliacion), nunca otras.
TERMINOS_AFILIACION = 'ensayo-cond-qa-1'
ASOCIACION_1 = U(3)
ASOCIACION_2 = U(4)
CUENTA_C = 'qa-ensayo-us-c'
ADMIN_1 = 'qa-ensayo-as-1'
ADMIN_2 = 'qa-ensayo-as-2'
CUENTAS_AFILIACION = {
    CUENTA_C: {'nombre': 'Dueña QA C (ficticia)', 'correo': 'qa-103@example.invalid'},
    ADMIN_1: {'nombre': 'Administradora QA AS-1 (ficticia)', 'correo': 'qa-105@example.invalid', 'asociacion': ASOCIACION_1},
    ADMIN_2: {'nombre': 'Administrador QA AS-2 (ficticio)', 'correo': 'qa-106@example.invalid', 'asociacion': ASOCIACION_2},
}
# (a) Aprobaciones simultáneas: cada rancho pide alta a las dos asociaciones por la ruta real.
RANCHOS_APROBACION = tuple(U(21 + i) for i in range(4))
# (b) Bajas con el plazo ya vencido (preparadas por ORM: no se puede esperar cinco días hábiles)
# y una baja vigente que se confirma mientras corren los comandos de vencimiento.
RANCHOS_VENCIDOS = tuple(U(101 + i) for i in range(60))
RANCHO_BAJA_VIGENTE = U(201)
AFILIACIONES_VENCIDAS = tuple(U(3101 + i) for i in range(len(RANCHOS_VENCIDOS)))
SOLICITUDES_BAJA_VENCIDAS = tuple(U(3201 + i) for i in range(len(RANCHOS_VENCIDOS)))
AFILIACION_VIGENTE = U(3301)
SOLICITUD_BAJA_VIGENTE = U(3302)
COMANDOS_SIMULTANEOS = 3

DESCRIPCION = (
    'Base sintética de ensayo: ranchos ficticios A=U(1) y B=U(2); cuentas '
    f'{CUENTA_A} y {CUENTA_W} (rancho A) y {CUENTA_B} (rancho B), sin contraseña; '
    f'{len(ANIMALES)} hembras con estancia abierta y folio (madre D4-PARTO U(6001)/QA-MADRE-001 en A); '
    f'{len(CUENTAS_VERIFICACION)} cuentas de verificación (qa-ensayo-vf-NN) sin contraseña, con teléfono '
    '+52 33 1200 NNNN y correo @example.invalid declarados y sin verificar; '
    f'API-021: rancho ficticio U(9) con su dueña {CUENTA_P} (permisos de dueña en el vínculo), catálogo '
    f'PELIBUEY/BLANCO y {len(ANIMALES_PARTOS)} hembras para la ruta real de partos. '
    f'API-013: asociaciones ficticias U(3) y U(4) con {ADMIN_1} y {ADMIN_2}, dueña {CUENTA_C} de '
    f'{len(RANCHOS_APROBACION)} ranchos para aprobaciones simultáneas, {len(RANCHOS_VENCIDOS)} ranchos con una baja '
    'de afiliación cuyo plazo venció hace una hora y 1 rancho con una baja vigente (preparadas por ORM).'
)
