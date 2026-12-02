from django.db.models import OuterRef, Prefetch, Subquery
from rest_framework.exceptions import PermissionDenied, NotFound, ValidationError
from rest_framework.response import Response
from rest_framework import serializers
from apps.accounts.access_policy import PermissionCode
from apps.core.domain import DomainAPIView, actor_stay, write_operation, require_access, metadata, ranch_today
from apps.core.responses import request_id_for
from apps.animals.serializers import AssessmentInput
from apps.animals.domain_models import ReproductiveAssessment
from apps.animals.models import Medicion
from . import serializers as inputs
from .assessments import assessment_data, create_assessment
from .models import HealthProduct, HealthApplication
from . import services


class TreatmentsView(DomainAPIView):
    filters = {'fecha_desde': inputs.StrictDate().run_validation, 'fecha_hasta': inputs.StrictDate().run_validation,
               'producto_id': inputs.UUID4Field().run_validation}

    def get(self, request, ranch_id, animal_id):
        stay = actor_stay(request.user, ranch_id, animal_id, PermissionCode.HEALTH_READ, section='HEALTH')
        start = request.query_params.get('fecha_desde')
        end = request.query_params.get('fecha_hasta')
        if start and end and start > end:
            raise ValidationError({'fecha_hasta': 'El final del intervalo no puede anteceder al inicio.'})
        rows = HealthApplication.objects.filter(stay__ranch_id=ranch_id, animal_id=animal_id).exclude(
            stay__status='ANNULLED',
        ).select_related('product', 'responsible', 'created_by')
        if start:
            rows = rows.filter(effective_date__gte=start)
        if end:
            rows = rows.filter(effective_date__lte=end)
        if 'producto_id' in request.query_params:
            rows = rows.filter(product__identity=request.query_params['producto_id'])
        response = self.page(rows, services.treatment_data)
        response.data['meta']['retiro'] = services.withdrawal(stay, ranch_today(stay.ranch))
        return response

    def post(self, request, ranch_id, animal_id):
        values = self.input(inputs.TreatmentInput)
        return Response(write_operation(request.user, ranch_id, PermissionCode.HEALTH_CAPTURE, values,
            'TREATMENT_CREATE', str(animal_id), request_id_for(request),
            lambda ranch: services.create_treatment(request.user, ranch, animal_id, values), section='HEALTH'), status=201)


class TreatmentCorrectionView(DomainAPIView):
    def post(self, request, ranch_id, animal_id, treatment_id):
        values = self.input(inputs.TreatmentCorrectionInput)
        permission = services.treatment_correction_permission(request.user, ranch_id, values)
        return Response(write_operation(request.user, ranch_id, permission, values,
            'TREATMENT_CORRECTION', str(treatment_id), request_id_for(request),
            lambda ranch: services.correct_treatment(request.user, ranch, animal_id, treatment_id, values), section='HEALTH'))


class MissingResolutionView(DomainAPIView):
    def post(self, request, ranch_id, animal_id, report_id):
        values = self.input(inputs.MissingResolutionInput)
        return Response(write_operation(request.user, ranch_id, PermissionCode.ANIMAL_EDIT_DIRECT, values,
            'MISSING_RESOLUTION', str(report_id), request_id_for(request),
            lambda ranch: services.resolve_missing(request.user, ranch, animal_id, report_id, values)))


class AlertsView(DomainAPIView):
    filters = {'animal_id': inputs.UUID4Field().run_validation,
               'tipo': serializers.ChoiceField(choices=['WITHDRAWAL', 'WEANING', 'EVIDENCE', 'REVIEW']).run_validation,
               'status': serializers.ChoiceField(choices=['ACTIVE', 'NOT_VERIFIED', 'ENDED']).run_validation,
               'fecha_corte': inputs.StrictDate().run_validation}

    def get(self, request, ranch_id):
        if request.query_params.get('tipo') == 'WEANING':
            from apps.animals.weaning_alert_views import pending_weaning_alerts
            from apps.ranches.models import Ranch

            require_access(request.user, ranch_id, PermissionCode.ANIMAL_CAPTURE, section='INVENTORY')
            ranch = Ranch.objects.get(pk=ranch_id)
            raw_cut = request.query_params.get('fecha_corte')
            today = ranch_today(ranch)
            cut = inputs.StrictDate().run_validation(raw_cut) if raw_cut else today
            if cut > today:
                raise ValidationError({'fecha_corte': 'El corte no puede ser futuro.'})
            if request.query_params.get('status', 'ACTIVE') != 'ACTIVE':
                return self.list_page([])
            return self.list_page(list(pending_weaning_alerts(request.user, ranch, cut, request.query_params.get('animal_id'))))

        require_access(request.user, ranch_id, PermissionCode.HEALTH_READ, section='HEALTH')
        from apps.animals.models import EstanciaAnimal
        rows = EstanciaAnimal.objects.filter(ranch_id=ranch_id).exclude(status='ANNULLED').select_related('ranch')
        if 'animal_id' in request.query_params:
            rows = rows.filter(animal_id=request.query_params['animal_id'])
        result = []
        if request.query_params.get('tipo', 'WITHDRAWAL') != 'WITHDRAWAL':
            return self.list_page([])
        for stay in rows:
            cut = inputs.StrictDate().run_validation(request.query_params['fecha_corte']) if 'fecha_corte' in request.query_params else ranch_today(stay.ranch)
            if cut > ranch_today(stay.ranch):
                raise ValidationError({'fecha_corte': 'El corte no puede ser futuro.'})
            result.extend({**alert, 'animal_id': str(stay.animal_id), 'tipo': 'WITHDRAWAL'} for alert in services.alerts(stay, cut))
        if 'status' in request.query_params:
            result = [item for item in result if item['estado'] == request.query_params['status']]
        return self.list_page(result)


class FactView(DomainAPIView):
    kind = None
    permission = None

    def post(self, request, ranch_id, animal_id):
        values = self.input(inputs.FactInput)
        if ('causa' in values and self.kind != 'DEATH') or 'alertas_reconocidas' in values:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'non_field_errors': 'Campos no admitidos para este hecho.'})
        return Response(write_operation(request.user, ranch_id, self.permission, values,
            'ANIMAL_' + self.kind, str(animal_id), request_id_for(request),
            lambda ranch: services.create_fact(request.user, ranch, animal_id, self.kind, values)), status=201)


class ExternalExitView(DomainAPIView):
    def post(self, request, ranch_id):
        values = self.input(inputs.ExternalExitInput)
        permission = PermissionCode.MORTALITY_CAPTURE if values['tipo'] in ('SLAUGHTER', 'SACRIFICIO') else PermissionCode.MOVEMENT_CONFIRM
        if 'importe_mxn' in values:
            require_access(request.user, ranch_id, PermissionCode.FINANCE_CAPTURE, section='FINANCE')
        request_id = request_id_for(request)
        return Response(write_operation(request.user, ranch_id, permission, values,
            'EXTERNAL_EXIT', str(ranch_id), request_id,
            lambda ranch: services.external_exit(request.user, ranch, values, request_id)), status=201)


class HealthProductsView(DomainAPIView):
    filters = {'tipo': serializers.ChoiceField(choices=['MEDICATION', 'VACCINE', 'OTHER']).run_validation,
               'nombre': inputs.NameField(max_length=120).run_validation,
               'status': serializers.ChoiceField(choices=['ACTIVE', 'INACTIVE']).run_validation}
    def get(self, request):
        services.catalog_ranch(request.user)
        latest_revision = HealthProduct.objects.filter(identity=OuterRef('identity')).order_by('-revision').values('revision')[:1]
        rows = HealthProduct.objects.filter(
            revision=Subquery(latest_revision), active=request.query_params.get('status', 'ACTIVE') == 'ACTIVE',
        )
        if 'tipo' in request.query_params:
            rows = rows.filter(kind=request.query_params['tipo'])
        if 'nombre' in request.query_params:
            rows = rows.filter(name__icontains=request.query_params['nombre'])
        return self.page(rows, services.product_data)

    def post(self, request):
        values = self.input(inputs.ProductInput)
        ranch_id = services.catalog_ranch(request.user, write=True)

        def create(ranch):
            require_access(request.user, ranch.pk, PermissionCode.HEALTH_VALIDATE_CLINICAL, professional=True, section='HEALTH')
            row = HealthProduct.objects.create(**metadata(request.user), name=values['nombre'], kind=values['tipo'], unit=values['unidad'],
                details={key: values[key] for key in services.PRODUCT_DETAIL_FIELDS if key in values})
            return row, services.product_data(row)

        return Response(write_operation(request.user, ranch_id, PermissionCode.HEALTH_VALIDATE_CLINICAL, values,
            'HEALTH_PRODUCT_CREATE', None, request_id_for(request), create, section='HEALTH'), status=201)


class HealthProductDetailView(HealthProductsView):
    http_method_names = ['patch', 'options']

    def patch(self, request, product_id):
        from apps.accounts.services import _advisory_lock
        from apps.core.exceptions import VersionConflict
        values = self.input(inputs.ProductUpdateInput)
        ranch_id = services.catalog_ranch(request.user, write=True)
        source = HealthProduct.objects.filter(identity=product_id).order_by('revision').first()
        if source is None:
            raise NotFound()
        if source.created_by_id != request.user.pk:
            raise PermissionDenied()

        def create(ranch):
            require_access(request.user, ranch.pk, PermissionCode.HEALTH_VALIDATE_CLINICAL, professional=True, section='HEALTH')
            _advisory_lock('health-product-version', str(product_id))
            previous = HealthProduct.objects.filter(identity=product_id).order_by('-revision').first()
            if values['base_version'] != previous.revision:
                raise VersionConflict()
            revision = previous.revision + 1
            details = {key: values[key] for key in services.PRODUCT_DETAIL_FIELDS if key in values}
            row = HealthProduct.objects.create(**metadata(request.user), identity=product_id, revision=revision, version=revision,
                name=values.get('nombre', previous.name), kind=values.get('tipo', previous.kind), unit=values.get('unidad', previous.unit),
                active=values.get('activo', previous.active), details={**previous.details, **details})
            return row, services.product_data(row), {'action': 'UPDATE', 'before': services.product_data(previous)}

        return Response(write_operation(request.user, ranch_id, PermissionCode.HEALTH_VALIDATE_CLINICAL, values,
            'HEALTH_PRODUCT_VERSION', str(product_id), request_id_for(request), create, section='HEALTH'))


class AssessmentsView(DomainAPIView):
    filters = {'fecha_desde': inputs.StrictDate().run_validation, 'fecha_hasta': inputs.StrictDate().run_validation}

    def get(self, request, ranch_id, animal_id):
        actor_stay(request.user, ranch_id, animal_id, PermissionCode.REPRODUCTION_READ, section='REPRODUCTION')
        start = request.query_params.get('fecha_desde')
        end = request.query_params.get('fecha_hasta')
        if start and end and start > end:
            raise ValidationError({'fecha_hasta': 'El final del intervalo no puede anteceder al inicio.'})
        rows = ReproductiveAssessment.objects.filter(stay__ranch_id=ranch_id, animal_id=animal_id)
        if start:
            rows = rows.filter(effective_date__gte=start)
        if end:
            rows = rows.filter(effective_date__lte=end)
        rows = rows.select_related('responsible', 'stay__ranch').prefetch_related(
            'evidence', Prefetch('measurements', queryset=Medicion.objects.select_related('responsible')),
        )
        return self.page(rows, assessment_data)

    def post(self, request, ranch_id, animal_id):
        values = self.input(AssessmentInput)
        return Response(write_operation(request.user, ranch_id, PermissionCode.REPRODUCTION_VALIDATE_APTITUDE, values,
            'REPRODUCTIVE_ASSESSMENT', str(animal_id), request_id_for(request),
            lambda ranch: create_assessment(request.user, ranch, animal_id, values), section='REPRODUCTION'), status=201)
