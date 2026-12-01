"""Carga la base sintética del ensayo (ranchos A/B, cuentas y hembras). Solo bases de ensayo."""

from datetime import date, datetime, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.core.models import Animal, EstanciaAnimal, FolioEstancia, Ranch, Vinculo

from . import datos

# Corte de creación de la base común de §11.4.1.
CREACION_BASE = datetime(2025, 12, 1, 18, 0, tzinfo=dt_timezone.utc)


def cargar_base_sintetica():
    """Crea (o reutiliza) las entidades sintéticas. Repetible: no duplica."""
    User = get_user_model()
    with transaction.atomic():
        cuentas = {}
        for usuario, info in datos.CUENTAS.items():
            cuenta, creada = User.objects.get_or_create(
                username=usuario,
                defaults={'first_name': info['nombre'], 'email': info['correo']},
            )
            if creada:
                cuenta.set_unusable_password()
                cuenta.save(update_fields=['password'])
            cuentas[usuario] = cuenta

        # Cuentas de verificación (API-005): contacto declarado y sin verificar, sin vínculos.
        for usuario, info in datos.CUENTAS_VERIFICACION.items():
            cuenta, creada = User.objects.get_or_create(
                username=usuario,
                defaults={'nombre': info['nombre'], 'phone': info['telefono'], 'email': info['correo']},
            )
            if creada:
                cuenta.set_unusable_password()
                cuenta.save(update_fields=['password'])

        ranchos = {}
        for rancho_id, letra, duena in (
            (datos.RANCHO_A, 'A', datos.CUENTA_A),
            (datos.RANCHO_B, 'B', datos.CUENTA_B),
        ):
            ranchos[rancho_id], _ = Ranch.objects.get_or_create(
                id=rancho_id,
                defaults={
                    'name': f'Rancho QA {letra} sintético',
                    'country': 'México',
                    'state': 'Jalisco',
                    'municipality': 'Municipio QA',
                    'locality': f'Localidad {letra}',
                    'descriptive_location': f'Instalación ficticia {letra}',
                    'timezone': 'America/Mexico_City',
                    'official_owner': cuentas[duena],
                    'created_by': cuentas[duena],
                    'created_by_type': 'USER',
                    'updated_by': cuentas[duena],
                },
            )

        for usuario, info in datos.CUENTAS.items():
            Vinculo.objects.get_or_create(
                user=cuentas[usuario],
                ranch=ranchos[info['rancho']],
                status='ACTIVE',
                defaults={
                    'scope_type': 'RANCH',
                    'profile': info['perfil'],
                    'permissions': [],
                    'valid_from': CREACION_BASE,
                    'principal': True,
                    'created_by': cuentas[usuario],
                    'updated_by': cuentas[usuario],
                },
            )

        for animal_id, rancho_id, folio in datos.ANIMALES:
            responsable = cuentas[datos.CUENTA_W if rancho_id == datos.RANCHO_A else datos.CUENTA_B]
            animal, _ = Animal.objects.get_or_create(
                id=animal_id,
                defaults={
                    'sex': 'FEMALE',
                    'breed_code': 'PELIBUEY',
                    'breed_catalog_version': '1.0',
                    'color_code': 'BLANCO',
                    'color_catalog_version': '1.0',
                    'registry_status': 'PROVISIONAL',
                    'registered_at': CREACION_BASE,
                    'birth_date': date(2024, 1, 1),
                    'created_by': responsable,
                    'created_by_type': 'USER',
                    'updated_by': responsable,
                },
            )
            estancia, _ = EstanciaAnimal.objects.get_or_create(
                id=datos.estancia_de(animal_id),
                defaults={
                    'animal': animal,
                    'ranch': ranchos[rancho_id],
                    'entry_date': date(2026, 10, 1),
                    'entry_reason': 'COMPRA',
                    'custodian': responsable,
                    'status': 'OPEN',
                    'created_by': responsable,
                    'updated_by': responsable,
                },
            )
            FolioEstancia.objects.get_or_create(
                estancia=estancia,
                ranch=ranchos[rancho_id],
                defaults={
                    'folio': folio,
                    'folio_normalizado': folio.upper(),
                    'valid_from': timezone.now(),
                    'status': 'EFFECTIVE',
                    'created_by': responsable,
                    'updated_by': responsable,
                },
            )
        partos = cargar_partos_producto(User)
    return {
        'cuentas': len(cuentas), 'cuentas_verificacion': len(datos.CUENTAS_VERIFICACION),
        'ranchos': len(ranchos), 'animales': len(datos.ANIMALES), **partos,
    }


def cargar_partos_producto(User):
    """API-021: lo que la ruta real de partos exige y la base común no trae. Repetible.

    Una dueña con los permisos de su perfil en el vínculo, identidad pública fija (el parto
    declara a su responsable por ella), catálogo central de raza y color y sus propias madres.
    """
    from apps.animals.domain_models import AnimalCatalogValue
    from apps.ranches.services import OWNER_PERMISSIONS

    info = datos.CUENTAS_PARTOS[datos.CUENTA_P]
    duena, creada = User.objects.get_or_create(
        username=datos.CUENTA_P,
        defaults={'nombre': info['nombre'], 'email': info['correo'], 'public_id': info['public_id']},
    )
    if creada:
        duena.set_unusable_password()
        duena.save(update_fields=['password'])
    rancho, _ = Ranch.objects.get_or_create(
        id=datos.RANCHO_PARTOS,
        defaults={
            'name': 'Rancho QA P sintético', 'country': 'México', 'state': 'Jalisco',
            'municipality': 'Municipio QA', 'locality': 'Localidad P',
            'descriptive_location': 'Instalación ficticia P', 'timezone': 'America/Mexico_City',
            'official_owner': duena, 'created_by': duena, 'created_by_type': 'USER', 'updated_by': duena,
        },
    )
    Vinculo.objects.get_or_create(
        user=duena, ranch=rancho, status='ACTIVE',
        defaults={
            'scope_type': 'RANCH', 'profile': 'OWNER', 'permissions': OWNER_PERMISSIONS,
            'valid_from': CREACION_BASE, 'principal': True, 'created_by': duena, 'updated_by': duena,
        },
    )
    for tipo, codigo in datos.CATALOGO_PARTOS:
        AnimalCatalogValue.objects.get_or_create(
            kind=tipo, code=codigo, version='1.0', defaults={'label': f'{codigo} (catálogo sintético de ensayo)'},
        )
    for animal_id, folio in datos.ANIMALES_PARTOS:
        animal, _ = Animal.objects.get_or_create(
            id=animal_id,
            defaults={
                'sex': 'FEMALE', 'breed_code': 'PELIBUEY', 'breed_catalog_version': '1.0',
                'color_code': 'BLANCO', 'color_catalog_version': '1.0', 'registry_status': 'PROVISIONAL',
                'registered_at': CREACION_BASE, 'birth_date': date(2024, 1, 1),
                'created_by': duena, 'created_by_type': 'USER', 'updated_by': duena,
            },
        )
        estancia, _ = EstanciaAnimal.objects.get_or_create(
            id=datos.estancia_de(animal_id),
            defaults={
                'animal': animal, 'ranch': rancho, 'entry_date': date(2026, 10, 1), 'entry_reason': 'COMPRA',
                'custodian': duena, 'status': 'OPEN', 'created_by': duena, 'updated_by': duena,
            },
        )
        FolioEstancia.objects.get_or_create(
            estancia=estancia, ranch=rancho,
            defaults={
                'folio': folio, 'folio_normalizado': folio.upper(), 'valid_from': CREACION_BASE,
                'status': 'EFFECTIVE', 'created_by': duena, 'updated_by': duena,
            },
        )
    return {'cuentas_partos': len(datos.CUENTAS_PARTOS), 'animales_partos': len(datos.ANIMALES_PARTOS)}
