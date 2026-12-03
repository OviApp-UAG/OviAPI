"""Historial operativo sintético del seed integral de demostración."""
from datetime import timedelta
from itertools import islice
from uuid import uuid4

from django.db.models import Exists, OuterRef

from apps.accounts.access_policy import PermissionCode as P
from apps.animals.domain_models import AnimalFact
from apps.animals.models import EstanciaAnimal
from apps.animals.projections import state_input
from apps.commercial import serializers as offer_inputs, services as offers
from apps.core.domain import json_data, ranch_today, write_operation
from apps.finances import serializers as finance_inputs, services as finances
from apps.health import serializers as health_inputs, services as health
from apps.health.models import HealthProduct
from apps.nutrition import serializers as nutrition_inputs, services as nutrition
from apps.nutrition.models import NutritionProfileVersion


RULE = 'seed_demo_integral'
MONTHLY_EXPENSES = (
    ('FEED', 'Reposición mensual de forraje y alimento', 31, 51),
    ('LABOR', 'Jornales de revisión de corrales y manejo del rebaño', 22, 36),
    ('MEDICINE_HEALTH', 'Insumos para la jornada de manejo sanitario', 7, 16),
    ('TRANSPORT', 'Traslado programado de alimento de la bodega', 11, 22),
    ('MAINTENANCE', 'Reparación de cercos, bebederos y sombra', 13, 27),
    ('SERVICES', 'Servicio de limpieza y mantenimiento de instalaciones', 8, 18),
)
MONTHLY_INCOME = (
    ('PRODUCT_SALE', 'Venta de esquilmo y composta de la operación'),
    ('SERVICES', 'Recuperación por uso compartido de equipo pecuario'),
    ('OTHER_INCOME', 'Recuperación de insumos compartidos con productores vecinos'),
    ('SUPPORT', 'Aportación de mejora de infraestructura del predio'),
)
OFFER_NOTES = (
    'DEMO · Ovinos de recría. Consulta disponibilidad y fecha estimada de entrega.',
    'DEMO · Ejemplar para consulta de la asociación. Se confirma manejo y condición antes de acordar una visita.',
    'DEMO · Ejemplar para reposición de hato. Precio sujeto a confirmación al revisar el animal.',
)
HEALTH_NOTES = (
    'DEMO · Seguimiento preventivo del lote tras el cambio de potrero.',
    'DEMO · Registro de cartilla de la jornada sanitaria de manejo.',
    'DEMO · Revisión individual posterior al manejo del corral.',
    'DEMO · Seguimiento programado de condición del lote tras el pesaje.',
)


def _validated(serializer, **payload):
    result = serializer(data={'operation_id': str(uuid4()), **payload})
    result.is_valid(raise_exception=True)
    return result.validated_data


def _month(anchor, months_ago):
    index = anchor.year * 12 + anchor.month - 1 - months_ago
    year, month = divmod(index, 12)
    return anchor.replace(year=year, month=month + 1, day=1)


def _entry(ctx, ranch, actor, day, entry_type, category, description, amount, **extra):
    values = _validated(
        finance_inputs.EntryCreate, fecha_hecho=day.isoformat(), tipo=entry_type,
        categoria_codigo=category, descripcion=description, importe_mxn=amount, **extra,
    )
    body, created = finances.create_entry(ranch.pk, actor, values, uuid4())
    if not created:
        raise RuntimeError(f'No se creó el asiento de demostración {category} de {ranch.name}: {body.get("_financial_error")!r}')
    ctx.stats['movimientos_financieros'] += 1


def _seed_finance(ctx, ranch, owner, herd_size, today, index):
    for offset in range(11, -1, -1):
        first = _month(today, offset)
        span = (today - first).days if offset == 0 else 22
        for item_index, item in enumerate(MONTHLY_EXPENSES[:3] + (MONTHLY_EXPENSES[3 + (offset + index) % 3],)):
            category, description, low, high = item
            day = first + timedelta(days=min(span, (item_index + 1) * 4 + ctx.rng.randint(0, 3)))
            pending = offset == 0 and (index + item_index) % 3 == 0
            amount = (herd_size * ctx.rng.randint(low, high) + ctx.rng.randint(42, 175)) * (1 + (index % 3 == 2))
            extra = {'estado_pago': 'PENDING'} if pending else {'estado_pago': 'PAID', 'fecha_pago': day.isoformat()}
            _entry(ctx, ranch, owner, day, 'EXPENSE', category, description, amount, **extra)
        category, description = MONTHLY_INCOME[(offset + 2 * index) % len(MONTHLY_INCOME)]
        day = first + timedelta(days=min(span, 10 + ctx.rng.randint(0, 8)))
        amount = herd_size * ctx.rng.randint(54, 153) + ctx.rng.randint(80, 420)
        _entry(ctx, ranch, owner, day, 'INCOME', category, description, amount,
               estado_pago='PAID', fecha_pago=day.isoformat())


def _seed_sale(ctx, ranch, owner, stay, today, index):
    day = today
    animal = stay.animal
    values = _validated(
        health_inputs.ExternalExitInput,
        animal_ids=[str(animal.pk)], tipo='EXTERNAL_SALE', fecha_efectiva=day.isoformat(),
        responsable_id=str(owner.public_id),
        versiones_origen=[{'animal_id': str(animal.pk), 'version': animal.version}],
        motivo='DEMO · Salida de un ejemplar por venta directa en el cierre del ciclo de recría.',
        destinatario_externo={'nombre': 'Unidad Pecuaria Lomas del Tule · DEMO', 'referencia': 'Comprador sintético'},
    )
    trace = uuid4()
    movement = write_operation(owner, ranch.pk, P.MOVEMENT_CONFIRM, values, 'EXTERNAL_EXIT', str(ranch.pk), trace,
                               lambda locked: health.external_exit(owner, locked, values, trace))
    amount = 4200 + ctx.rng.randint(350, 2400)
    _entry(
        ctx, ranch, owner, day, 'INCOME', 'ANIMAL_SALE',
        'Venta directa de ovino de recría vinculada a su salida', amount,
        estado_pago='PAID' if index % 3 else 'PENDING',
        fecha_pago=day.isoformat() if index % 3 else None,
        animal_id=str(animal.pk), movement_id=movement['id'], productive_fact_id=movement['id'],
    )
    ctx.stats['salidas_por_venta'] += 1


def _seed_purchases(ctx, ranch, owner, stays, today):
    first = _month(today, 11)
    purchases = [stay for stay in stays if stay.entry_reason == 'PURCHASE' and first <= stay.entry_date <= today]
    if not purchases:
        _entry(
            ctx, ranch, owner, today - timedelta(days=8), 'EXPENSE', 'ANIMAL_PURCHASE',
            'Compromiso de compra de ovinos de reposición, pendiente de pago y entrega',
            ctx.rng.randint(8400, 14800), estado_pago='PENDING',
            contraparte={'nombre': 'Unidad Pecuaria El Capulín · DEMO', 'referencia': 'Proveedor sintético'},
        )
        return
    for stay in ctx.rng.sample(purchases, min(3, len(purchases))):
        _entry(
            ctx, ranch, owner, stay.entry_date, 'EXPENSE', 'ANIMAL_PURCHASE',
            'Adquisición para reposición de hato vinculada al ingreso del ejemplar',
            ctx.rng.randint(3400, 6400), estado_pago='PAID', fecha_pago=stay.entry_date.isoformat(),
            animal_id=str(stay.animal_id),
        )


def _health_products():
    products = (
        ('Insumo sanitario de simulación de cartilla', 'OTHER'),
        ('Registro de vacunación demostrativa', 'VACCINE'),
        ('Registro de desparasitación demostrativa', 'MEDICATION'),
    )
    return [
        HealthProduct.objects.create(
            name=name, kind=kind, unit='registro', details={'fuente': 'Dato sintético. Sin indicación clínica ni dosis.'},
            created_by_type='SYSTEM', created_by_rule=RULE,
        )
        for name, kind in products
    ]


def _seed_health(ctx, ranch, owner, stays, products, today, index):
    cut = today - timedelta(days=365)
    sample_size = min(len(stays), 12 + min(18, len(stays) // 5))
    for visit, stay in enumerate(ctx.rng.sample(stays, sample_size)):
        start = max(cut, stay.entry_date)
        following = visit % 5 == 1
        count = 1 + (visit % 4 == 0 and (today - start).days > 24)
        if following:
            start = max(start, today - timedelta(days=21))
        offsets = sorted(ctx.rng.sample(range((today - start).days + 1), count))
        for repeat, offset in enumerate(offsets):
            day = start + timedelta(days=offset)
            product = products[(index + visit + repeat) % len(products)]
            values = _validated(
                health_inputs.TreatmentInput, fecha_efectiva=day.isoformat(),
                responsable_id=str(owner.public_id), producto_id=str(product.identity), producto_version=product.revision,
                cantidad=1, unidad=product.unit, via='Simulación de captura',
                motivo=HEALTH_NOTES[(visit + repeat) % len(HEALTH_NOTES)],
                **({'proxima_fecha': (today + timedelta(days=15 + visit)).isoformat()}
                   if following and repeat == count - 1 else {}),
            )
            write_operation(owner, ranch.pk, P.HEALTH_CAPTURE, values, 'TREATMENT_CREATE', str(stay.animal_id),
                            uuid4(), lambda locked: health.create_treatment(owner, locked, stay.animal_id, values),
                            section='HEALTH')
            ctx.stats['tratamientos_sinteticos'] += 1
    for stay_index, stay in enumerate(stays[:2]):
        first = max(stay.entry_date, today - timedelta(days=12 - index))
        scenarios = [('ISOLATION', first, 'DEMO · Observación preventiva separada del lote tras una revisión de manejo.')]
        if stay_index == 0 and first < today:
            scenarios.append(('REINTEGRATION', min(today, first + timedelta(days=4)),
                              'DEMO · Finalizó la observación programada y regresó a su lote.'))
        for kind, day, reason in scenarios:
            values = _validated(health_inputs.FactInput, fecha_efectiva=day.isoformat(),
                                responsable_id=str(owner.public_id), motivo=reason)
            write_operation(owner, ranch.pk, P.ISOLATION_CAPTURE, values, 'ANIMAL_' + kind, str(stay.animal_id), uuid4(),
                            lambda locked: health.create_fact(owner, locked, stay.animal_id, kind, values))
            ctx.stats['aislamientos' if kind == 'ISOLATION' else 'reintegraciones'] += 1


def _seed_nutrition(ctx, ranch, owner, today):
    ingredients = []
    for name, dry, price, protein in (
        ('Heno de alfalfa de referencia', 0.89, 7.8, 143),
        ('Maíz quebrado de referencia', 0.88, 8.5, 83),
        ('Avena de referencia', 0.9, 7.1, 103),
    ):
        values = _validated(
            nutrition_inputs.IngredientInput, nombre=name, unidad_compra='costal',
            kg_por_unidad=25, precio_mxn_kg_tco=price, fraccion_ms=dry,
            analisis=[{'nutriente_codigo': 'PROTEINA', 'valor': protein, 'unidad': 'g/kg', 'base': 'DM'}],
            fuente='DEMO · Insumos aritméticos simulados, sin análisis de laboratorio ni recomendación de uso.',
            fecha_fuente=(today - timedelta(days=110)).isoformat(),
        )
        data = write_operation(
            owner, ranch.pk, P.NUTRITION_MANAGE_DRAFT, values, 'INGREDIENT_VERSION_CREATE', str(ranch.pk), uuid4(),
            lambda locked: nutrition.create_ingredient(owner, locked, values), section='NUTRITION',
        )
        ingredients.append(data)
        ctx.stats['ingredientes_nutricionales'] += 1

    for pos, (name, criteria) in enumerate((
        ('Escenario combinado de gestación y lactancia', {'sexo': 'FEMALE', 'gestacion': 'CONFIRMED', 'lactancia': 'NURSING'}),
        ('Escenario de seguimiento en aislamiento', {'sanidad': 'ISOLATED'}),
    )):
        chronological_start = today - timedelta(days=90 - 20 * pos)
        values = _validated(
            nutrition_inputs.ProfileInput, nombre=name, especie='OVINO', categoria='ADULT',
            situacion_fisiologica=criteria.get('gestacion', criteria.get('sanidad')), criterios=criteria,
            fuente='DEMO · Borrador técnico de API-042. Parámetros de prueba sin dictamen profesional.',
            vigencia_desde=chronological_start.isoformat(), vigencia_hasta=(today + timedelta(days=90)).isoformat(),
            limites=[{'nutriente_codigo': 'PROTEINA', 'unidad': 'g/kg', 'base': 'DM', 'minimo': 110, 'maximo': 160}],
        )
        # La ruta de creación de perfil exige acreditación real. El seed
        # importa el borrador técnico validado, sin representar a un profesional.
        profile = NutritionProfileVersion.objects.create(
            ranch=ranch, name=values['nombre'], species=values['especie'], category=values['categoria'],
            physiological_state=values['situacion_fisiologica'], criteria=values['criterios'],
            source=values['fuente'], valid_from=values['vigencia_desde'], valid_until=values['vigencia_hasta'],
            limits=json_data(values['limites']), created_by_type='SYSTEM', created_by_rule=RULE,
        )
        ctx.stats['perfiles_nutricionales_borrador'] += 1
        fractions = (0.62, 0.38) if pos == 0 else (0.68, 0.32)
        composition = [
            {'ingrediente_id': row['id'], 'version': row['version'], 'fraccion': fraction}
            for row, fraction in zip(ingredients[:2], fractions)
        ]
        formula_payload = {
            'nombre': ('Ensayo aritmético de mezcla base' if pos == 0 else 'Ensayo aritmético de variante forrajera'),
            'base': 'TCO', 'ingredientes': composition, 'perfil_id': str(profile.identity),
            'perfil_version': profile.revision, 'vigencia_desde': chronological_start.isoformat(),
        }
        formula_id = None
        for revision in range(1, 3):
            if revision == 2:
                formula_payload = {
                    **formula_payload, 'base_version': revision - 1,
                    'motivo': 'DEMO · Registrar la revisión de comparación de ingredientes sin aprobar la fórmula.',
                    'ingredientes': [{**row, 'fraccion': fraction}
                                     for row, fraction in zip(composition, (0.65, 0.35))],
                }
            formula_inputs = _validated(nutrition_inputs.FormulaInput, **formula_payload)
            formula = write_operation(
                owner, ranch.pk, P.NUTRITION_MANAGE_DRAFT, formula_inputs, 'FORMULA_VERSION_CREATE',
                str(formula_id or ranch.pk), uuid4(),
                lambda locked: nutrition.create_formula(owner, locked, formula_inputs, formula_id), section='NUTRITION',
            )
            formula_id = formula['id']
            ctx.stats['versiones_formula_borrador'] += 1
            evaluation_payload = {
                'formula_id': formula_id, 'formula_version': formula['version'], 'perfil_id': str(profile.identity),
                'perfil_version': profile.revision,
                'fecha_aplicacion': (chronological_start + timedelta(days=10 * revision)).isoformat(),
            }
            if revision == 2:
                evaluation_payload['sustituciones'] = [{
                    'ingrediente_origen_id': ingredients[1]['id'], 'version_origen': ingredients[1]['version'],
                    'ingrediente_destino_id': ingredients[2]['id'], 'version_destino': ingredients[2]['version'],
                    'fraccion': formula_payload['ingredientes'][1]['fraccion'],
                }]
            evaluation = _validated(nutrition_inputs.EvaluationInput, **evaluation_payload)
            write_operation(
                owner, ranch.pk, P.NUTRITION_READ, evaluation, 'FORMULA_EVALUATE', str(ranch.pk), uuid4(),
                lambda locked: nutrition.evaluate(owner, locked, evaluation), section='NUTRITION',
            )
            ctx.stats['evaluaciones_nutricionales'] += 1
            if revision == 2:
                ctx.stats['comparaciones_nutricionales'] += 1


def _seed_offers(ctx, ranch, owner, stays, today, index):
    if not owner.email.lower().endswith('@example.test'):
        return
    available = (stay for stay in stays[2:] if state_input(stay, today)['estado_inventario'] == 'ACTIVE')
    for pos, stay in enumerate(islice(available, 2 + index % 2)):
        values = _validated(
            offer_inputs.OfferInput, animal_id=str(stay.animal_id), photo_ids=[],
            descripcion=OFFER_NOTES[(pos + index) % len(OFFER_NOTES)],
            precio_mxn=ctx.rng.randint(4400, 7200) if pos % 2 == 0 else None,
            municipio=ranch.municipality, visibilidad='ASSOCIATION',
            contacto_autorizado={'canal': 'EMAIL', 'valor': owner.email, 'consentimiento': True},
        )
        offers.write(owner, ranch.pk, 'prepare', values, 'OFFER_CREATE', str(ranch.pk), uuid4(),
                     lambda locked: offers.create_draft(owner, locked, values))
        ctx.stats['ofertas_borrador'] += 1


def seed_operations(ctx, herds):
    products = _health_products()
    ctx.stats['productos_sanitarios_sinteticos'] += len(products)
    for index, (ranch, owner, herd) in enumerate(zip(ctx.ranches, ctx.owners, herds, strict=True)):
        today = min(ctx.today, ranch_today(ranch))
        _seed_finance(ctx, ranch, owner, len(herd), today, index)
        terminal = AnimalFact.objects.filter(
            stay_id=OuterRef('pk'), kind__in=['DEATH', 'EXIT', 'MISSING'], annulled=False,
        )
        herd_order = {animal.pk: pos for pos, animal in enumerate(herd)}
        stays = list(
            EstanciaAnimal.objects.filter(ranch=ranch, status='OPEN', entry_date__lte=today,
                                          animal_id__in=herd_order)
            .annotate(terminal=Exists(terminal)).filter(terminal=False)
            .exclude(animal__registry_status__in=['UNDER_REVIEW', 'ANNULLED'])
            .select_related('animal', 'ranch')
        )
        stays.sort(key=lambda stay: (stay.entry_date, stay.animal.birth_date or stay.entry_date, herd_order[stay.animal_id]))
        if not stays:
            raise RuntimeError(f'El rancho sintético {ranch.name} no tiene animales aptos.')
        _seed_purchases(ctx, ranch, owner, stays, today)
        sold = next((
            stay for stay in reversed(stays)
            if stay.animal.birth_date and (today - stay.animal.birth_date).days >= 140
            and not stay.animal.partos.exists() and state_input(stay, today)['estado_inventario'] == 'ACTIVE'
        ), None)
        if sold is not None:
            _seed_sale(ctx, ranch, owner, sold, today, index)
            stays.remove(sold)
        _seed_health(ctx, ranch, owner, stays, products, today, index)
        _seed_nutrition(ctx, ranch, owner, today)
        _seed_offers(ctx, ranch, owner, stays, today, index)
