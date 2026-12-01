from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, NotFound, ValidationError
from rest_framework.response import Response
from rest_framework import serializers
from apps.accounts.access_policy import PermissionCode
from apps.accounts.credentials import ProfessionalAccreditation
from apps.core.domain import DomainAPIView, actor_stay, write_operation, require_access, metadata, ranch_today, require_responsible, evidence_for
from apps.core.domain import effective_time
from apps.core.responses import request_id_for
from apps.animals.serializers import AssessmentInput
from apps.animals.domain_models import ReproductiveAssessment
from . import serializers as inputs
from .models import HealthProduct, HealthApplication
from . import services
from . import lotes


class TreatmentsView(DomainAPIView):
    filters = {'fecha_desde': inputs.StrictDate().run_validation, 'fecha_hasta': inputs.StrictDate().run_validation,
               'producto_id': inputs.UUID4Field().run_validation}

    def get(self, request, ranch_id, animal_id):
        stay = actor_stay(request.user, ranch_id, animal_id, PermissionCode.HEALTH_READ, section='HEALTH')
        rows = HealthApplication.objects.filter(stay__ranch_id=ranch_id, animal_id=animal_id).select_related(
            'product', 'responsible', 'created_by', 'batch_member').order_by('effective_date', 'pk')
        if 'fecha_desde' in request.query_params:
            rows = rows.filter(effective_date__gte=request.query_params['fecha_desde'])
        if 'fecha_hasta' in request.query_params:
            rows = rows.filter(effective_date__lte=request.query_params['fecha_hasta'])
        if 'producto_id' in request.query_params:
            rows = rows.filter(product__identity=request.query_params['producto_id'])
        response = self.list_page([services.treatment_data(row) for row in rows])
        response.data['meta']['retiro'] = services.withdrawal(stay, ranch_today(stay.ranch))
        return response

    def post(self, request, ranch_id, animal_id):
        values = self.input(inputs.TreatmentInput)
        result = write_operation(request.user, ranch_id, PermissionCode.HEALTH_CAPTURE, values,
            'TREATMENT_CREATE', str(animal_id), request_id_for(request),
            lambda ranch: services.create_treatment(request.user, ranch, animal_id, values), section='HEALTH')
        return Response({'success': True, 'data': result,
                         'meta': {'receipt': services.receipt_for(request.user, values['operation_id'])}}, status=201)


class TreatmentBatchesView(DomainAPIView):
    """POST R/treatment-batches/: un lote, una operación y un acuse (DOC-002 §1.6.7, ADR-005)."""
    http_method_names = ['post', 'options']

    def post(self, request, ranch_id):
        values = self.input(inputs.TreatmentBatchInput)
        result = write_operation(request.user, ranch_id, PermissionCode.HEALTH_CAPTURE, values,
            lotes.KIND, str(ranch_id), request_id_for(request),
            lambda ranch: lotes.create_batch(request.user, ranch, values), section='HEALTH')
        # El envío y cada reintento leen el mismo lote ya confirmado; nada se vuelve a aplicar.
        # write_operation ya revisó cuenta y permiso de captura. El detalle del lote se entrega
        # solo a quien hoy tiene consulta sanitaria; sin ella quedan la identidad y el acuse
        # (ADR-005: el resultado guardado no es un permiso de lectura).
        try:
            data = lotes.batch_data(lotes.get_batch(request.user, ranch_id, result['id']))
        except (PermissionDenied, NotFound):
            data = result
        return Response({'success': True, 'data': data,
                         'meta': {'receipt': services.receipt_for(request.user, values['operation_id'])}}, status=201)


class TreatmentBatchDetailView(DomainAPIView):
    """GET R/treatment-batches/{id}/: solo lectura; no crea avisos ni toca las cartillas."""
    http_method_names = ['get', 'options']

    def get(self, request, ranch_id, batch_id):
        return Response(lotes.batch_data(lotes.get_batch(request.user, ranch_id, batch_id)))


class TreatmentCorrectionView(DomainAPIView):
    def post(self, request, ranch_id, animal_id, treatment_id):
        values = self.input(inputs.TreatmentCorrectionInput)
        result = write_operation(request.user, ranch_id, PermissionCode.HEALTH_CAPTURE, values,
            'TREATMENT_CORRECTION', str(treatment_id), request_id_for(request),
            lambda ranch: services.correct_treatment(request.user, ranch, animal_id, treatment_id, values), section='HEALTH')
        return Response({'success': True, 'data': result,
                         'meta': {'receipt': services.receipt_for(request.user, values['operation_id'])}})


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
            require_access(request.user, ranch_id, PermissionCode.FINANCE_CAPTURE)
        return Response(write_operation(request.user, ranch_id, permission, values,
            'EXTERNAL_EXIT', str(ranch_id), request_id_for(request),
            lambda ranch: services.external_exit(request.user, ranch, values)), status=201)


class HealthProductsView(DomainAPIView):
    filters = {'tipo': serializers.ChoiceField(choices=['MEDICATION', 'VACCINE', 'OTHER']).run_validation,
               'nombre': inputs.NameField(max_length=120).run_validation,
               'status': serializers.ChoiceField(choices=['ACTIVE', 'INACTIVE']).run_validation}
    def get(self, request):
        from apps.ranches.models import Vinculo
        eligible = False
        for ranch_id in Vinculo.objects.filter(user=request.user, scope_type='RANCH', status='ACTIVE').values_list('ranch_id', flat=True):
            try:
                require_access(request.user, ranch_id, PermissionCode.HEALTH_READ, section='HEALTH')
                eligible = True
                break
            except (PermissionDenied, NotFound):
                continue
        if not eligible:
            raise PermissionDenied()
        rows = HealthProduct.objects.filter(active=request.query_params.get('status', 'ACTIVE') == 'ACTIVE').order_by('name', 'revision')
        if 'tipo' in request.query_params:
            rows = rows.filter(kind=request.query_params['tipo'])
        if 'nombre' in request.query_params:
            rows = rows.filter(name__icontains=request.query_params['nombre'])
        return self.list_page([{'id': str(row.identity), 'version': row.revision, 'nombre': row.name,
                               'tipo': row.kind, 'unidad': row.unit, **row.details} for row in rows])

    def post(self, request):
        values = self.input(inputs.ProductInput)
        now = timezone.now()
        credential = ProfessionalAccreditation.objects.filter(user=request.user, active=True, valid_from__lte=now).filter(
            Q(valid_until__isnull=True) | Q(valid_until__gt=now)).first()
        if credential is None:
            raise PermissionDenied()
        def create(ranch):
            require_access(request.user, ranch.pk, PermissionCode.HEALTH_VALIDATE_CLINICAL, professional=True, section='HEALTH')
            row = HealthProduct.objects.create(**metadata(request.user), name=values['nombre'], kind=values['tipo'], unit=values['unidad'],
                details={k: v for k, v in values.items() if k not in ('operation_id', 'nombre', 'tipo', 'unidad')})
            return row, {'id': str(row.identity), 'version': row.revision, 'nombre': row.name, 'tipo': row.kind, 'unidad': row.unit}
        return Response(write_operation(request.user, credential.ranch_id, PermissionCode.HEALTH_VALIDATE_CLINICAL, values,
            'HEALTH_PRODUCT_CREATE', None, request_id_for(request), create, section='HEALTH'), status=201)


class HealthProductDetailView(HealthProductsView):
    http_method_names = ['patch', 'options']

    def patch(self, request, product_id):
        from apps.accounts.services import _advisory_lock
        from apps.core.exceptions import VersionConflict
        values = self.input(inputs.ProductUpdateInput)
        current = HealthProduct.objects.filter(identity=product_id).order_by('-revision').first()
        if current is None:
            raise NotFound()
        if current.created_by_id != request.user.pk:
            raise PermissionDenied()
        now = timezone.now()
        credential = ProfessionalAccreditation.objects.filter(user=request.user, active=True, valid_from__lte=now).filter(
            Q(valid_until__isnull=True) | Q(valid_until__gt=now)).first()
        if credential is None:
            raise PermissionDenied()
        def create(ranch):
            require_access(request.user, ranch.pk, PermissionCode.HEALTH_VALIDATE_CLINICAL, professional=True, section='HEALTH')
            _advisory_lock('health-product-version', str(product_id))
            previous = HealthProduct.objects.filter(identity=product_id).order_by('-revision').first()
            if values['base_version'] != previous.revision:
                raise VersionConflict()
            row = HealthProduct.objects.create(**metadata(request.user), identity=product_id, revision=previous.revision + 1,
                name=values.get('nombre', previous.name), kind=values.get('tipo', previous.kind), unit=values.get('unidad', previous.unit),
                active=values.get('activo', previous.active),
                details={**previous.details, **{k: v for k, v in values.items() if k not in ('operation_id', 'base_version', 'nombre', 'tipo', 'unidad', 'activo')}})
            return row, {'id': str(row.identity), 'version': row.revision, 'nombre': row.name, 'tipo': row.kind, 'unidad': row.unit, 'activo': row.active}
        return Response(write_operation(request.user, credential.ranch_id, PermissionCode.HEALTH_VALIDATE_CLINICAL, values,
            'HEALTH_PRODUCT_VERSION', str(product_id), request_id_for(request), create, section='HEALTH'))


class AssessmentsView(DomainAPIView):
    def get(self, request, ranch_id, animal_id):
        actor_stay(request.user, ranch_id, animal_id, PermissionCode.REPRODUCTION_READ, section='REPRODUCTION')
        rows = ReproductiveAssessment.objects.filter(stay__ranch_id=ranch_id, animal_id=animal_id).order_by('effective_date', 'pk')
        return self.list_page([{'id': str(row.pk), 'version': row.version, 'resultado': row.result,
                               'fecha_efectiva': row.effective_date, 'observaciones': row.observations,
                               'protocolo_ref': row.protocol, 'anulada': row.annulled} for row in rows])

    def post(self, request, ranch_id, animal_id):
        values = self.input(AssessmentInput)
        def create(ranch):
            require_access(request.user, ranch_id, PermissionCode.REPRODUCTION_VALIDATE_APTITUDE, professional=True, section='REPRODUCTION')
            stay = actor_stay(request.user, ranch_id, animal_id, PermissionCode.REPRODUCTION_VALIDATE_APTITUDE, on=values['fecha_efectiva'], lock=True, section='REPRODUCTION')
            if values['fecha_efectiva'] > ranch_today(ranch):
                raise ValidationError({'fecha_efectiva': 'No declares una evaluación futura como realizada.'})
            responsible = require_responsible(ranch_id, values['responsable_id'])
            require_access(responsible, ranch_id, PermissionCode.REPRODUCTION_VALIDATE_APTITUDE, professional=True, section='REPRODUCTION')
            if values.get('proxima_revision') and values['proxima_revision'] < values['fecha_efectiva']:
                raise ValidationError({'proxima_revision': 'La siguiente revisión no puede anteceder a esta.'})
            row = ReproductiveAssessment.objects.create(**metadata(request.user), animal_id=animal_id, stay=stay,
                effective_date=values['fecha_efectiva'], responsible=responsible,
                effective_time=effective_time(values['fecha_efectiva'], values.get('hora_efectiva')),
                result=values['resultado'], protocol=values['protocolo_ref'], observations=values['observaciones'],
                next_review=values.get('proxima_revision'))
            row.evidence.set(evidence_for(ranch_id, values.get('evidence_ids', []), ['REPRODUCTIVE_ASSESSMENT', 'CLINICAL']))
            from apps.animals.models import Medicion
            ids = values.get('mediciones', [])
            measurements = list(Medicion.objects.filter(pk__in=ids, animal_id=animal_id, stay__ranch_id=ranch_id))
            if len(set(ids)) != len(ids) or len(measurements) != len(ids):
                raise ValidationError({'mediciones': 'Las mediciones no corresponden al animal y ámbito.'})
            row.measurements.set(measurements)
            return row, {'id': str(row.pk), 'version': row.version, 'resultado': row.result,
                         'fecha_efectiva': row.effective_date, 'protocolo_ref': row.protocol,
                         'observaciones': row.observations, 'responsable_id': values['responsable_id']}
        return Response(write_operation(request.user, ranch_id, PermissionCode.REPRODUCTION_VALIDATE_APTITUDE, values,
            'REPRODUCTIVE_ASSESSMENT', str(animal_id), request_id_for(request), create, section='REPRODUCTION'), status=201)
