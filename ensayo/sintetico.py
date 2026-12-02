"""Carga la base sintética del ensayo (ranchos A/B, cuentas y hembras). Solo bases de ensayo."""

from datetime import date, datetime, timedelta, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.associations.services import SECCIONES_INSTITUCIONALES
from apps.core.models import (
    Afiliacion, Animal, Association, EstanciaAnimal, FolioEstancia, Ranch, Solicitud, Vinculo,
)

from . import datos

# Corte de creación de la base común de §11.4.1.
CREACION_BASE = datetime(2025, 12, 1, 18, 0, tzinfo=dt_timezone.utc)

# API-013: las rutas reales de afiliación deciden con la política de API-009, que exige el
# permiso concedido en el vínculo. Se concede todo el techo del perfil.
PERMISOS_DUENA = sorted(p.value for p in PROFILE_CATALOG['1.0']['OWNER'].max_permissions)
PERMISOS_ADMINISTRADOR = sorted(p.value for p in PROFILE_CATALOG['1.0']['ASSOCIATION_ADMIN'].max_permissions)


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
        afiliacion = _cargar_afiliacion(User)
    return {
        'cuentas': len(cuentas), 'cuentas_verificacion': len(datos.CUENTAS_VERIFICACION),
        'ranchos': len(ranchos), 'animales': len(datos.ANIMALES), **partos, **afiliacion,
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


def _cargar_afiliacion(User):
    """API-013: asociaciones, administradores, dueña C, sus ranchos y las bajas preparadas.

    Las bajas se preparan por ORM con fechas pasadas porque el plazo real es de cinco días
    hábiles; son el estado que dejaría la ruta de baja (afiliación WITHDRAWAL_PENDING y su
    Solicitud WITHDRAWAL pendiente). Sus eventos previos de auditoría no se fabrican: el ensayo
    solo cuenta los eventos que producen la confirmación y el comando.
    """
    cuentas = {}
    for usuario, info in datos.CUENTAS_AFILIACION.items():
        cuenta, creada = User.objects.get_or_create(
            username=usuario, defaults={'nombre': info['nombre'], 'email': info['correo']},
        )
        if creada:
            cuenta.set_unusable_password()
            cuenta.save(update_fields=['password'])
        cuentas[usuario] = cuenta
    duena = cuentas[datos.CUENTA_C]
    for numero, (asociacion_id, admin) in enumerate(((datos.ASOCIACION_1, datos.ADMIN_1),
                                                       (datos.ASOCIACION_2, datos.ADMIN_2)), 1):
        asociacion, _ = Association.objects.get_or_create(
            id=asociacion_id, defaults={'name': f'Asociación QA AS-{numero} (ficticia)',
                                        'description': 'Asociación ficticia para ensayos'},
        )
        Vinculo.objects.get_or_create(
            user=cuentas[admin], association=asociacion, status='ACTIVE',
            defaults={'scope_type': 'ASSOCIATION', 'profile': 'ASSOCIATION_ADMIN',
                      'permissions': PERMISOS_ADMINISTRADOR, 'valid_from': CREACION_BASE,
                      'created_by': cuentas[admin], 'updated_by': cuentas[admin]},
        )
    asociacion_1 = Association.objects.get(pk=datos.ASOCIACION_1)
    todos = (*datos.RANCHOS_APROBACION, *datos.RANCHOS_VENCIDOS, datos.RANCHO_BAJA_VIGENTE)
    ranchos = {}
    for indice, rancho_id in enumerate(todos, 1):
        ranchos[rancho_id], _ = Ranch.objects.get_or_create(
            id=rancho_id,
            defaults={
                'name': f'Rancho QA C-{indice:02d} sintético', 'country': 'México', 'state': 'Jalisco',
                'municipality': 'Municipio QA', 'locality': f'Localidad C-{indice:02d}',
                'descriptive_location': 'Instalación ficticia C', 'timezone': 'America/Mexico_City',
                'official_owner': duena, 'created_by': duena, 'created_by_type': 'USER', 'updated_by': duena,
            },
        )
        Vinculo.objects.get_or_create(
            user=duena, ranch=ranchos[rancho_id], status='ACTIVE',
            defaults={'scope_type': 'RANCH', 'profile': 'OWNER', 'permissions': PERMISOS_DUENA,
                      'valid_from': CREACION_BASE, 'created_by': duena, 'updated_by': duena},
        )
    ahora = timezone.now()
    vencida_en = ahora - timedelta(hours=1)
    preparadas = (
        *((r, a, s, vencida_en - timedelta(days=7), vencida_en)
          for r, a, s in zip(datos.RANCHOS_VENCIDOS, datos.AFILIACIONES_VENCIDAS, datos.SOLICITUDES_BAJA_VENCIDAS)),
        (datos.RANCHO_BAJA_VIGENTE, datos.AFILIACION_VIGENTE, datos.SOLICITUD_BAJA_VIGENTE,
         ahora - timedelta(hours=1), ahora + timedelta(days=7)),
    )
    admin = cuentas[datos.ADMIN_1]
    for rancho_id, afiliacion_id, solicitud_id, pedida_en, vence_en in preparadas:
        activa_desde = pedida_en - timedelta(days=30)
        afiliacion, creada = Afiliacion.objects.get_or_create(
            id=afiliacion_id,
            defaults={
                'ranch': ranchos[rancho_id], 'association': asociacion_1, 'status': 'WITHDRAWAL_PENDING',
                'shared_sections': list(SECCIONES_INSTITUCIONALES), 'terms_version': datos.TERMINOS_AFILIACION,
                'requested_by': duena, 'requested_at': activa_desde - timedelta(days=1), 'active_from': activa_desde,
                'withdrawal_requested_at': pedida_en, 'withdrawal_due_at': vence_en, 'version': 3,
                'created_by': duena, 'updated_by': duena,
            },
        )
        if not creada:
            continue
        Solicitud.objects.create(
            kind='AFFILIATION', ranch=ranchos[rancho_id], association=asociacion_1, afiliacion=afiliacion,
            resource_version=1, status='APPROVED', requested_by=duena, requested_at=afiliacion.requested_at,
            decision='APPROVE', resolved_by=admin, resolved_at=activa_desde,
            resolution_reason='Alta preparada para el ensayo de concurrencia', version=2,
            created_by=duena, updated_by=admin,
        )
        Solicitud.objects.create(
            id=solicitud_id, kind='WITHDRAWAL', ranch=ranchos[rancho_id], association=asociacion_1,
            afiliacion=afiliacion, resource_version=3, proposed_changes=[{'field': 'status', 'value': 'ENDED'}],
            motivo='Baja preparada para el ensayo de concurrencia', status='PENDING', requested_by=duena,
            requested_at=pedida_en, created_by=duena, updated_by=duena,
        )
    return {'cuentas_afiliacion': len(cuentas), 'ranchos_afiliacion': len(ranchos),
            'bajas_preparadas': len(preparadas)}
