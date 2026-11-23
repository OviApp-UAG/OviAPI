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


DESCRIPCION = (
    'Base sintética de ensayo: ranchos ficticios A=U(1) y B=U(2); cuentas '
    f'{CUENTA_A} y {CUENTA_W} (rancho A) y {CUENTA_B} (rancho B), sin contraseña; '
    f'{len(ANIMALES)} hembras con estancia abierta y folio (madre D4-PARTO U(6001)/QA-MADRE-001 en A).'
)
