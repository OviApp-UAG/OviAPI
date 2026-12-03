"""Comprueba un ensayo local de seed_demo por HTTP, con sesiones reales WEB y MOBILE."""

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo


class ValidationError(RuntimeError):
    """Una diferencia entre la respuesta real y el resultado esperado."""


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def loopback_origin(value):
    try:
        url = urlsplit(value)
        valid = (
            url.scheme == 'http' and url.hostname in ('127.0.0.1', '::1')
            and url.port and not url.username and not url.password
            and url.path in ('', '/') and not url.query and not url.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError('Indica un origen HTTP loopback con puerto explícito.')
    return value.rstrip('/')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(self, origin):
        self.origin = origin
        self.jar = CookieJar()
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(self.jar), NoRedirect())
        self.token = None

    def request(self, path, body=None, expected=(200,), raw=False):
        headers = {'Accept': 'application/json'}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        payload = None
        if body is not None:
            headers.update({'Origin': self.origin, 'Content-Type': 'application/json'})
            csrf = next((cookie.value for cookie in self.jar if cookie.name == 'csrftoken'), '')
            if csrf:
                headers['X-CSRFToken'] = csrf
            payload = json.dumps(body).encode('utf-8')
        request = Request(self.origin + path, data=payload, headers=headers)
        try:
            with self.opener.open(request, timeout=20) as response:
                require(response.status in expected, f'{path}: HTTP {response.status}, se esperaba {expected}.')
                if raw:
                    return response.status
                try:
                    return json.load(response)
                except (UnicodeError, ValueError) as exc:
                    raise ValidationError(f'{path}: la API no respondió con JSON válido.') from exc
        except HTTPError as exc:
            if exc.code in expected and raw:
                return exc.code
            raise ValidationError(f'{path}: HTTP {exc.code}, se esperaba {expected}.') from None
        except (OSError, URLError):
            raise ValidationError(f'{path}: no se pudo obtener respuesta de la API local.') from None

    def data(self, path, body=None):
        response = self.request('/api/v1' + path, body)
        require(isinstance(response, dict) and response.get('success') is True and 'data' in response,
                f'{path}: el cuerpo no cumple el sobre de éxito de OviAPI.')
        return response['data']

    def rows(self, path, query=None):
        url = f'{path}?{urlencode({"page_size": 100, **(query or {})})}'
        rows = self.data(url)
        require(isinstance(rows, list), f'{path}: se esperaba una lista.')
        return rows

    def denies(self, path):
        return self.request('/api/v1' + path, expected=(403, 404), raw=True)

    def login(self, identifier, password, client_type):
        if client_type == 'WEB':
            self.request('/admin/login/', raw=True)
            require(any(cookie.name == 'csrftoken' for cookie in self.jar),
                    'El inicio WEB requiere que Django emita una cookie CSRF.')
        data = self.data('/auth/login/', {
            'identifier': identifier, 'password': password, 'client_type': client_type,
            'device_id': str(uuid4()), 'device_name': 'Auditoría local de datos sintéticos',
        })
        require(isinstance(data, dict) and isinstance(data.get('access_token'), str) and data['access_token'],
                'OviAPI no entregó un token de acceso.')
        if client_type == 'WEB':
            refresh = [cookie for cookie in self.jar if cookie.name == 'ovi_refresh_token']
            require('refresh_token' not in data and len(refresh) == 1 and refresh[0].path == '/api/v1/auth/',
                    'El inicio WEB debe entregar el token de renovación solo en una cookie de autenticación.')
        else:
            require(bool(data.get('refresh_token')), 'El inicio MOBILE debe entregar un token de renovación.')
        self.token = data['access_token']
        profile = self.data('/auth/me/')
        require(bool(profile.get('id')) and isinstance(profile.get('memberships'), list),
                'El perfil propio debe identificar la cuenta y sus vínculos.')
        return profile


@dataclass
class Results:
    checks: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)
    notes: dict = field(default_factory=dict)

    def check(self, name, test, summarize=None):
        try:
            value = test()
        except ValidationError as exc:
            self.errors[name] = str(exc)
            return None
        except (KeyError, TypeError, ValueError, ArithmeticError, IndexError):
            self.errors[name] = 'El cuerpo no contiene los campos o valores esperados.'
            return None
        self.checks[name] = summarize(value) if summarize else True if value is None else value
        return value


def credentials(file):
    try:
        rows = json.loads(file.read_text(encoding='utf-8'))
        require(
            isinstance(rows, list) and len(rows) == 7 and all(
                isinstance(row, dict) and isinstance(row.get('correo'), str)
                and row['correo'].lower().endswith('@example.test')
                and isinstance(row.get('contrasena'), str) and row['contrasena'] for row in rows
            ), 'El archivo privado debe contener las siete cuentas de ejemplo.'
        )
        primary = {
            'correo': os.environ['OVI_DEMO_PRIMARY_EMAIL'],
            'contrasena': os.environ['OVI_DEMO_PRIMARY_PASSWORD'],
            'telefono': os.environ.get('OVI_DEMO_PRIMARY_PHONE'),
        }
        require(primary['correo'] and primary['contrasena'], 'Faltan las credenciales principales en el entorno.')
        require(len({row['correo'].lower() for row in [*rows, primary]}) == 8,
                'Se esperan ocho correos distintos.')
    except (OSError, UnicodeError, ValueError, KeyError):
        raise ValidationError('No se pudieron cargar las credenciales privadas de demo.') from None
    return [*rows, primary]


def nonempty(rows, label):
    require(len(rows) > 0, f'{label}: no hay registros disponibles.')
    return rows


def id_of(row, field='id'):
    return str(UUID(row[field]))


def ranch_scope(profile, owner_only=False):
    return {
        id_of(link, 'scope_id') for link in profile['memberships']
        if link['scope_type'] == 'RANCH' and (not owner_only or link['profile'] == 'OWNER')
    }


def association_scope(profile):
    return {
        id_of(link, 'scope_id') for link in profile['memberships'] if link['scope_type'] == 'ASSOCIATION'
    }


def check_inventory(client, ranch, cut):
    result = client.data(f'/ranches/{ranch}/inventory/?fecha_corte={cut}')
    living = result['vivos']
    require(result['corte'] == cut.isoformat() and isinstance(living, int) and living > 0
            and living == len(set(result['animales'])) and isinstance(result['conciliacion'], dict),
            'El inventario de corte debe incluir identidades vivas únicas y conciliación.')
    return living


def cash_path(base, cut):
    dates = urlencode({'fecha_desde': cut - timedelta(days=366), 'fecha_hasta': cut})
    return f'{base}/reports/cash/?{dates}'


def check_cash(client, base, cut):
    data = client.data(cash_path(base, cut))
    income = Decimal(data['cobros_confirmados_mxn'])
    expenses = Decimal(data['pagos_confirmados_total_mxn'])
    require(data['moneda'] == 'MXN' and data['is_net_profit'] is False and income > 0 and expenses > 0
            and income - expenses == Decimal(data['saldo_caja_mxn']),
            'El reporte MXN debe tener cobros y pagos reales y un saldo conciliado.')
    return 'MXN conciliado'


def check_indicator(client, base, cut, living):
    rows = client.data(f'{base}/indicators/?fecha_corte={cut}&codigos=INVENTARIO_VIVO_CORTE')
    require(isinstance(rows, list) and len(rows) == 1, 'Falta el indicador de inventario al corte.')
    row = rows[0]
    require(row['codigo'] == 'INVENTARIO_VIVO_CORTE' and row['fecha_corte'] == cut.isoformat()
            and row['valor'] == living and bool(row['formula']),
            'El indicador no coincide con el inventario vivo del corte.')
    return living


def check_ficha(client, base):
    def selected_child():
        births = nonempty(client.rows(f'{base}/births/', {'ordering': 'fecha_efectiva'}), 'Partos')
        for birth in births:
            for child in birth.get('crias', []):
                if child.get('estado_inventario') == 'ACTIVE':
                    return birth, child
        raise ValidationError('Los partos consultados no incluyen una cría viva visible.')

    birth, child = selected_child()
    animal = id_of(child)
    route = f'{base}/animals/{animal}'
    detail = client.data(route + '/')
    require(detail['id'] == animal and detail['sexo'] in ('FEMALE', 'MALE')
            and bool(detail['folio']) and bool(detail['fecha_nacimiento']) and isinstance(detail['faltantes'], list),
            'La ficha de la cría no conserva los datos de identificación esperados.')
    genealogy = client.data(route + '/genealogy/')
    require(genealogy['animal_id'] == animal and genealogy['profundidad'] == 3 and any(
        edge['hijo_id'] == animal and edge['rol'] == 'MOTHER' and edge['progenitor_id'] == birth['madre_id']
        for edge in genealogy['vinculos']
    ), 'La genealogía de la cría no recupera la madre registrada en el parto.')
    weights = nonempty(client.rows(route + '/weights/'), 'Pesos de la cría')
    require(len(weights) > 1 and all(
        row['animal_id'] == animal and row['fecha_efectiva'] >= detail['fecha_nacimiento']
        and Decimal(str(row['peso_kg'])) > 0 for row in weights
    ), 'Los pesos deben incluir evolución y pertenecer a la cría después de su nacimiento.')
    return {'parto': 'consultado', 'ficha': 'consultada', 'genealogia': 'madre vinculada', 'pesos': len(weights)}


def check_health(client, base, cut):
    animals = client.rows(base + '/animals/', {'fecha_corte': cut})
    for animal in animals:
        treatments = client.rows(f'{base}/animals/{id_of(animal)}/treatments/')
        if treatments:
            require(all(row.get('id') and row.get('fecha_efectiva') for row in treatments),
                    'Sanidad: el historial carece de identificadores o fechas.')
            return len(treatments)
    raise ValidationError('No apareció historial sanitario en la primera página del rancho.')


def check_nutrition(client, base):
    profiles = nonempty(client.rows(base + '/nutrition-profiles/'), 'Perfiles nutricionales de demo')
    formulae = nonempty(client.rows(base + '/formulas/'), 'Fórmulas de demo')
    require(all(row['status'] == 'DRAFT' for row in profiles + formulae),
            'Los perfiles y las fórmulas de demo deben seguir en borrador.')
    return {'perfiles_borrador': len(profiles), 'versiones_formula_borrador': len(formulae)}


def check_offers(client):
    offers = nonempty(client.rows('/offers/', {'status': 'DRAFT'}), 'Ofertas del dueño')
    offer_id = id_of(offers[0])
    detail = client.data(f'/offers/{offer_id}/')
    require(detail['id'] == offer_id and detail['status'] == 'DRAFT' and detail['descripcion'],
            'Las ofertas propias deben mostrar el borrador y su descripción.')
    return len(offers)


def check_primary_transfers(client, ranches):
    outgoing = []
    for ranch in sorted(ranches):
        rows = client.rows(f'/ranches/{ranch}/transfers/', {'direction': 'salida'})
        require(all(row['origen_ranch_id'] == ranch and row['destino_ranch_id'] != ranch
                    and row['animal_ids'] for row in rows),
                'Las propuestas deben relacionar el rancho de origen con animales y un destino distinto.')
        outgoing.extend(rows)
    counts = counts_by_state(nonempty(outgoing, 'Propuestas de traslado de los ranchos propios'))
    require(counts.get('DRAFT'), 'Falta al menos un traslado propio listo para revisar como borrador.')
    return counts


def institutional_cash(client, scope, cut, affiliations, ranch, association):
    row = next((item for item in affiliations.get(ranch, ()) if item['association_id'] == association
                and item['status'] in ('ACTIVE', 'WITHDRAWAL_PENDING')), None)
    require(row is not None, 'El dueño no recuperó la afiliación activa del rancho compartido.')
    if 'FINANCE' in row['shared_sections']:
        return check_cash(client, scope, cut)
    return {'sin_comparticion_financiera': client.denies(cash_path(scope, cut))}


def check_association(client, association, cut, inventories, affiliations, report, index):
    base = f'/associations/{association}'
    directory = report.check(f'asociacion_{index}.directorio', lambda: nonempty(
        client.rows(base + '/ranches/'), 'Ranchos afiliados del ámbito'), summarize=len)
    if not directory:
        return set()
    ids = {id_of(row) for row in directory}
    report.check(f'asociacion_{index}.ambito_compartido', lambda: require(
        all(id_of(row['affiliation'], 'association_id') == association and row['affiliation']['status'] in
            ('ACTIVE', 'WITHDRAWAL_PENDING') and not {'direccion', 'latitude', 'longitude'}.intersection(row)
            for row in directory), 'El directorio contiene una afiliación ajena o ubicación exacta.'))
    report.check(f'asociacion_{index}.afiliaciones', lambda: check_requests(client, base, association))
    report.check(f'asociacion_{index}.equipo', lambda: len(nonempty(
        client.rows(base + '/members/'), 'Equipo institucional')))
    report.check(f'asociacion_{index}.correction-requests', lambda: counts_by_type(
        client.rows(base + '/correction-requests/'), 'kind'))
    for resource in ('birth-reviews', 'duplicate-reviews', 'member-invitations'):
        report.check(f'asociacion_{index}.{resource}', lambda resource=resource: counts_by_state(
            client.rows(f'{base}/{resource}/')))
    for ranch_index, ranch in enumerate(sorted(ids), 1):
        scope = f'{base}/ranches/{ranch}'
        if ranch in inventories:
            report.check(f'asociacion_{index}.indicador_{ranch_index}', lambda: check_indicator(
                client, scope, cut, inventories[ranch]))
        report.check(f'asociacion_{index}.caja_{ranch_index}', lambda: institutional_cash(
            client, scope, cut, affiliations, ranch, association))
    return ids


def counts_by_state(rows):
    counts = {}
    for row in rows:
        status = row['status']
        counts[status] = counts.get(status, 0) + 1
    return counts


def counts_by_type(rows, kind):
    groups = {}
    for row in rows:
        groups.setdefault(row[kind], []).append(row)
    return {key: counts_by_state(items) for key, items in groups.items()}


def check_requests(client, base, association):
    rows = nonempty(client.rows(base + '/affiliation-requests/'), 'Solicitudes de afiliación')
    require(all(id_of(row, 'association_id') == association and id_of(row, 'ranch_id') for row in rows),
            'La bandeja de afiliación contiene un ámbito ajeno.')
    return counts_by_state(rows)


def authenticate(origin, accounts, report):
    sessions = []
    for index, account in enumerate(accounts, 1):
        client_type = 'WEB' if index <= 3 else 'MOBILE'
        client = Client(origin)

        def login():
            phone = account.get('telefono') if index == 8 else None
            profile = client.login(phone or account['correo'], account['contrasena'], client_type)
            require(profile['email'].lower() == account['correo'].lower()
                    and (not phone or profile['telefono'] == phone),
                    'La sesión autenticada no coincide con la cuenta esperada.')
            require(profile['memberships'], 'La cuenta autenticada no tiene vínculos activos.')
            if client_type == 'WEB':
                require(bool(association_scope(profile)), 'La cuenta institucional no tiene asociación activa.')
            else:
                require(bool(ranch_scope(profile)), 'La cuenta operativa no tiene rancho activo.')
                client.ranch_permissions = {
                    permission for link in profile['memberships'] if link['scope_type'] == 'RANCH'
                    for permission in link['permissions']
                }
            sessions.append((client, profile, index))
            return {'cliente': client_type, 'vinculos': len(profile['memberships'])}

        report.check(f'cuenta_{index}.{client_type}', login)
    return sessions


def check_scope(origin, accounts, cut, report):
    report.check('salud', lambda: require(
        Client(origin).request('/api/health/') == {'status': 'ok', 'service': 'OviAPI'},
        'El endpoint de salud de OviAPI no reportó disponibilidad.'))
    if 'salud' in report.errors:
        return
    sessions = authenticate(origin, accounts, report)
    if len(sessions) != 8:
        return
    primary, profile, _ = sessions[-1]
    require(ranch_scope(profile, owner_only=True), 'La cuenta principal debe ser dueña de al menos un rancho.')
    ownership = {}
    for client, profile, index in sessions:
        for ranch in ranch_scope(profile, owner_only=True):
            ownership[ranch] = (client, index)
    require(len(ownership) == 7, 'Los vínculos de dueño deben cubrir los siete ranchos.')
    inventories = {}
    affiliations = {}
    for index, (ranch, (client, account_index)) in enumerate(ownership.items(), 1):
        base = f'/ranches/{ranch}'
        report.check(f'rancho_{index}.detalle_dueno_{account_index}', lambda: require(
            id_of(client.data(base + '/')) == ranch, 'La ficha del rancho no coincide con su vínculo.'))
        total = report.check(f'rancho_{index}.inventario', lambda: check_inventory(client, ranch, cut))
        if total:
            inventories[ranch] = total
        report.check(f'rancho_{index}.caja', lambda: check_cash(client, base, cut))
        affiliation_rows = report.check(
            f'rancho_{index}.afiliaciones', lambda: client.rows(base + '/affiliations/'),
            summarize=counts_by_state,
        )
        if affiliation_rows is not None:
            affiliations[ranch] = affiliation_rows
    report.check('inventario_total_vivo', lambda: require(
        len(inventories) == 7 and 350 <= sum(inventories.values()) <= 500,
        'La población viva agregada no cae en el intervalo de demo de 350 a 500.'))
    report.checks['total_ovinos_vivos'] = sum(inventories.values())

    primary_ranch = next(ranch for ranch, (_, owner_index) in ownership.items() if owner_index == 8)
    primary_base = f'/ranches/{primary_ranch}'
    report.check('principal.ficha_genealogia_pesos', lambda: check_ficha(primary, primary_base))
    report.check('principal.sanidad', lambda: check_health(primary, primary_base, cut))
    report.check('principal.nutricion', lambda: check_nutrition(primary, primary_base))
    report.check('principal.destetes', lambda: len(nonempty(primary.rows(primary_base + '/weanings/'), 'Destetes')))
    report.check('principal.reproduccion', lambda: len(nonempty(
        primary.rows(primary_base + '/breeding-events/'), 'Empadres registrados')))
    report.check('principal.traslados_preparados', lambda: check_primary_transfers(
        primary, [ranch for ranch, (_, owner_index) in ownership.items() if owner_index == 8]))
    foreign_ranch = next(ranch for ranch, (_, owner_index) in ownership.items() if owner_index != 8)
    report.check('principal.denegacion_rancho_ajeno', lambda: primary.denies(f'/ranches/{foreign_ranch}/inventory/'))
    draft_owner = next(client for client, profile, index in sessions if 3 < index < 8 and ranch_scope(profile, owner_only=True))
    report.check('productor.ofertas_borrador', lambda: check_offers(draft_owner))

    associates = [(client, profile) for client, profile, index in sessions if index <= 3]
    admins = {
        id_of(link, 'scope_id'): client for client, profile in associates for link in profile['memberships']
        if link['scope_type'] == 'ASSOCIATION' and 'vinculo.manage_institutional_members' in link['permissions']
    }
    require(len(admins) == 2, 'Deben existir administradores autorizados en dos asociaciones distintas.')
    a, b = admins
    own_a = check_association(admins[a], a, cut, inventories, affiliations, report, 1)
    own_b = check_association(admins[b], b, cut, inventories, affiliations, report, 2)
    by_association = {a: own_a, b: own_b}
    report.check('asociaciones.ranchos_disjuntos', lambda: require(
        bool(own_a and own_b) and own_a.isdisjoint(own_b),
        'Las asociaciones deben tener ranchos afiliados y directorios disjuntos.'))
    report.check('asociaciones.denegacion_directorio_ajeno', lambda: admins[a].denies(f'/associations/{b}/ranches/'))
    if own_b:
        ranch_b = sorted(own_b)[0]
        report.check('asociaciones.denegacion_rancho_ajeno_en_ambito_propio', lambda: admins[a].denies(
            f'/associations/{a}/ranches/{ranch_b}/indicators/?codigos=INVENTARIO_VIVO_CORTE'))
    report.check('productor.denegacion_ambito_institucional', lambda: primary.denies(f'/associations/{a}/ranches/'))
    report.check('asociaciones.archivo_historico', lambda: check_archives(affiliations, admins))
    check_limited_accounts(sessions, admins, by_association, cut, report)
    invitations = []
    privacy = []
    for client, _, index in sessions:
        received = report.check(f'cuenta_{index}.invitaciones', lambda: counts_by_state(client.rows('/invitations/')))
        if received:
            invitations.append(received)
        requests = report.check(f'cuenta_{index}.privacidad', lambda: counts_by_type(
            client.rows('/privacy-requests/', {'scope': 'own'}), 'request_type'))
        if requests:
            privacy.append(requests)
    report.check('invitacion_pendiente_demostrable', lambda: require(
        any(count.get('PENDING') for count in invitations), 'Ninguna cuenta de demo recibe una invitación pendiente.'))
    report.check('afiliacion_pendiente_demostrable', lambda: require(
        any(report.checks.get(f'asociacion_{index}.afiliaciones', {}).get('PENDING') for index in (1, 2)),
        'No hay solicitudes de afiliación pendientes para demostrar.'))
    report.check('privacidad.tipos_de_demo', lambda: require(
        set().union(*privacy) == {'ACCESS', 'RECTIFICATION', 'OPPOSITION', 'CANCELLATION', 'DISSOCIATION'},
        'No se recuperaron los cinco tipos de solicitudes de privacidad esperados en sus cuentas titulares.'))


def check_archives(affiliations, admins):
    ended = [(ranch, row) for ranch, rows in affiliations.items() for row in rows if row['status'] == 'ENDED']
    require(bool(ended), 'Falta una afiliación histórica para el archivo institucional.')
    for ranch, row in ended:
        association = id_of(row, 'association_id')
        identifier = id_of(row)
        archive = admins[association].data(f'/associations/{association}/archives/{identifier}/')
        summary = archive['affiliation']
        require(summary['id'] == identifier and summary['association_id'] == association
                and summary['ranch_id'] == ranch and summary['status'] == 'ENDED'
                and archive['snapshot_at'] and isinstance(archive['content'], dict),
                'El archivo histórico no conserva el corte o el ámbito esperado.')
    return len(ended)


def check_unaccredited_evaluator(client, profile, admin, association, directory):
    base = f'/associations/{association}'
    members = admin.rows(base + '/members/', {'status': 'ACTIVE'})
    member = next((row for row in members if row['user_id'] == profile['id']), None)
    require(member is not None and 'affiliation.read_shared' in member['permissions'],
            'El equipo debe conocer el vínculo del evaluador de demo.')
    assigned = set(member['ranch_ids'])
    require(assigned and assigned < directory, 'El evaluador debe tener un subconjunto real de ranchos asignados.')
    denial = client.request(f'/api/v1{base}/ranches/', expected=(403,), raw=True)
    return {'ranchos_asignados': len(assigned), 'http_sin_acreditacion': denial}


def check_unaccredited_vet(client, links, cut):
    require(all('animal.read' in link['permissions'] for link in links),
            'El perfil veterinario de demo debe tener vínculos con consulta declarada.')
    for link in links:
        ranch = id_of(link, 'scope_id')
        client.request(f'/api/v1/ranches/{ranch}/inventory/?fecha_corte={cut}', expected=(403,), raw=True)
    return {'ranchos_vinculados': len(links), 'http_sin_acreditacion': 403}


def check_limited_accounts(sessions, admins, directorates, cut, report):
    for client, profile, index in sessions:
        memberships = profile['memberships']
        if index <= 3:
            evaluator = next((link for link in memberships if link['profile'] == 'EVALUATOR_TECH'), None)
            if evaluator is None:
                continue
            scope = id_of(evaluator, 'scope_id')
            report.check('evaluador.asignacion_y_restriccion_profesional', lambda: check_unaccredited_evaluator(
                client, profile, admins[scope], scope, directorates[scope]))
        elif not ranch_scope(profile, owner_only=True):
            ranch = sorted(ranch_scope(profile))[0]
            veterinary = [link for link in memberships if link['profile'] == 'PRIVATE_VET']
            if veterinary:
                report.check('veterinario.vinculos_y_restriccion_profesional', lambda: check_unaccredited_vet(
                    client, veterinary, cut))
            else:
                report.check(f'cuenta_{index}.inventario_acotado', lambda: check_inventory(client, ranch, cut))
            dates = urlencode({'fecha_desde': cut - timedelta(days=30), 'fecha_hasta': cut})
            report.check(f'cuenta_{index}.denegacion_caja', lambda: client.denies(
                f'/ranches/{ranch}/reports/cash/?{dates}'))
            if any(link['profile'] == 'WORKER' for link in memberships):
                report.check('trabajador.recorte_de_perfil', lambda: require(
                    'measurement.capture' in client.ranch_permissions
                    and 'animal.capture' not in client.ranch_permissions,
                    'Se esperaba un trabajador con captura de pesos y sin captura de altas.'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--origin', type=loopback_origin, required=True)
    parser.add_argument('--credentials-file', type=Path, required=True)
    parser.add_argument('--cut', type=date.fromisoformat, default=datetime.now(ZoneInfo('America/Mexico_City')).date())
    args = parser.parse_args()
    report = Results()
    report.notes['evidencias'] = 'La comprobación local no presume acceso ni almacenamiento S3 publicado.'
    report.notes['evaluaciones_nutricionales'] = 'El contrato de cálculo usa POST y no se ejecuta en este auditor de lectura.'
    try:
        check_scope(args.origin, credentials(args.credentials_file), args.cut, report)
    except ValidationError as exc:
        report.errors['estructura_demo'] = str(exc)
    except (KeyError, StopIteration, TypeError, ValueError, ArithmeticError, IndexError):
        report.errors['estructura_demo'] = 'Las membresías o identidades de la demo no tienen la distribución esperada.'
    print(json.dumps({'comprobaciones': report.checks, 'fallos': report.errors, 'alcance': report.notes},
                     ensure_ascii=True, sort_keys=True))
    return 1 if report.errors else 0


if __name__ == '__main__':
    sys.exit(main())
