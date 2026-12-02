from rest_framework import serializers
from django.db.models import Q
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from apps.accounts.access_policy import PermissionCode as P
from apps.core.domain import DomainAPIView, actor_stay, ranch_today, write_operation, require_access, query_positive_integer
from apps.core.responses import request_id_for
from . import serializers as inputs
from . import approvals, services
from .models import DietAssignment, IngredientVersion, FormulaVersion, NutritionProfileVersion


class IngredientsView(DomainAPIView):
    filters = {'nombre': inputs.StrictCharField(max_length=120).run_validation,
               'status': serializers.ChoiceField(choices=['ACTIVE', 'INACTIVE']).run_validation}
    def get(self, request, ranch_id):
        require_access(request.user, ranch_id, P.NUTRITION_READ, section='NUTRITION')
        rows = IngredientVersion.objects.filter(ranch_id=ranch_id).order_by('name', 'identity', 'revision')
        if 'nombre' in request.query_params:
            rows = rows.filter(name__icontains=request.query_params['nombre'])
        if 'status' in request.query_params:
            rows = rows.filter(active=request.query_params['status'] == 'ACTIVE')
        return self.list_page([services.ingredient_data(row) for row in rows])

    def post(self, request, ranch_id, ingredient_id=None):
        values = self.input(inputs.IngredientInput)
        return Response(write_operation(request.user, ranch_id, P.NUTRITION_MANAGE_DRAFT, values,
            'INGREDIENT_VERSION_CREATE', str(ingredient_id) if ingredient_id else str(ranch_id), request_id_for(request),
            lambda ranch: services.create_ingredient(request.user, ranch, values, ingredient_id), section='NUTRITION'), status=201)


class NutritionProfilesView(DomainAPIView):
    filters = {'categoria': inputs.StrictCharField(max_length=40).run_validation, 'status': inputs.StrictCharField(max_length=20).run_validation}
    def get(self, request, ranch_id):
        require_access(request.user, ranch_id, P.NUTRITION_READ, section='NUTRITION')
        rows = NutritionProfileVersion.objects.filter(ranch_id=ranch_id).select_related(
            'validated_by', 'nutrition_review').order_by('name', 'revision')
        if 'categoria' in request.query_params:
            rows = rows.filter(category=request.query_params['categoria'])
        status = request.query_params.get('status')
        data = (services.profile_data(row) for row in rows)
        return self.list_page([row for row in data if not status or row['status'] == status])

    def post(self, request, ranch_id, identity=None):
        values = self.input(inputs.ProfileRevisionInput if identity else inputs.ProfileInput)
        return Response(write_operation(request.user, ranch_id, P.NUTRITION_VALIDATE, values,
            'NUTRITION_PROFILE_CREATE', str(identity or ranch_id), request_id_for(request),
            lambda ranch: services.create_profile(request.user, ranch, values, identity), section='NUTRITION'), status=201)


class FormulasView(DomainAPIView):
    filters = {'nombre': inputs.StrictCharField(max_length=120).run_validation,
               'status': inputs.StrictCharField(max_length=20).run_validation, 'perfil_id': inputs.UUID4Field().run_validation,
               'version': query_positive_integer}
    def get(self, request, ranch_id, formula_id=None):
        require_access(request.user, ranch_id, P.NUTRITION_READ, section='NUTRITION')
        rows = FormulaVersion.objects.filter(ranch_id=ranch_id).select_related('profile', 'validated_by', 'nutrition_review')
        if formula_id:
            rows = rows.filter(identity=formula_id)
            if 'version' in request.query_params:
                rows = rows.filter(revision=int(request.query_params['version']))
            row = rows.order_by('-revision').first()
            if row is None:
                raise NotFound()
            return Response(services.formula_data(row, include_names=True))
        rows = rows.order_by('name', 'revision')
        if 'nombre' in request.query_params:
            rows = rows.filter(name__icontains=request.query_params['nombre'])
        if 'perfil_id' in request.query_params:
            rows = rows.filter(profile__identity=request.query_params['perfil_id'])
        status = request.query_params.get('status')
        return self.list_page([services.formula_data(row, include_names=True) for row in rows
                               if not status or services.approval_data(row)['status'] == status])

    def post(self, request, ranch_id, formula_id=None):
        values = self.input(inputs.FormulaInput)
        return Response(write_operation(request.user, ranch_id, P.NUTRITION_MANAGE_DRAFT, values,
            'FORMULA_VERSION_CREATE', str(formula_id) if formula_id else str(ranch_id), request_id_for(request),
            lambda ranch: services.create_formula(request.user, ranch, values, formula_id), section='NUTRITION'), status=201)


class FormulaEvaluationsView(DomainAPIView):
    def post(self, request, ranch_id):
        values = self.input(inputs.EvaluationInput)
        return Response(write_operation(request.user, ranch_id, P.NUTRITION_READ, values,
            'FORMULA_EVALUATE', str(ranch_id), request_id_for(request),
            lambda ranch: services.evaluate(request.user, ranch, values), section='NUTRITION'), status=201)


class IngredientVersionsView(IngredientsView):
    http_method_names = ['post', 'options']


class FormulaVersionsView(FormulasView):
    http_method_names = ['post', 'options']


class NutritionProfileVersionsView(NutritionProfilesView):
    http_method_names = ['post', 'options']


class FormulaDetailView(FormulasView):
    http_method_names = ['get', 'head', 'options']


class NutritionCommandView(DomainAPIView):
    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        if isinstance(exc, services.NutritionConflict):
            response.data['error']['details'] = [exc.issue]
        return response


class NutritionProfileValidationView(NutritionCommandView):
    input_class = inputs.ProfileValidationInput
    model = NutritionProfileVersion
    kind = 'NUTRITION_PROFILE_VALIDATE'
    act = staticmethod(approvals.approve_version)

    def post(self, request, ranch_id, identity):
        values = self.input(self.input_class)
        return Response(write_operation(request.user, ranch_id, P.NUTRITION_VALIDATE, values,
            self.kind, str(identity), request_id_for(request),
            lambda ranch: self.act(request.user, ranch, self.model, identity, values), section='NUTRITION'))


class FormulaValidationView(NutritionProfileValidationView):
    input_class = inputs.FormulaValidationInput
    model = FormulaVersion
    kind = 'FORMULA_VALIDATE'


class NutritionProfileRevocationView(NutritionProfileValidationView):
    input_class = inputs.NutritionRevocationInput
    kind = 'NUTRITION_PROFILE_REVOKE'
    act = staticmethod(approvals.revoke_version)


class FormulaRevocationView(NutritionProfileRevocationView):
    model = FormulaVersion
    kind = 'FORMULA_REVOKE'


class NutritionProfileReviewView(DomainAPIView):
    model = NutritionProfileVersion

    def get(self, request, ranch_id, identity, revision):
        require_access(request.user, ranch_id, P.NUTRITION_VALIDATE, professional=True, section='NUTRITION')
        version = services.version_record(self.model, ranch_id, identity, revision)
        review = getattr(version, 'nutrition_review', None)
        if review is None:
            raise NotFound()
        return Response(approvals.review_data(review, version))


class FormulaReviewView(NutritionProfileReviewView):
    model = FormulaVersion


class DietAssignmentsView(NutritionCommandView):
    filters = {'status': serializers.ChoiceField(choices=DietAssignment.Status.values).run_validation,
               'fecha_desde': inputs.StrictDate().run_validation, 'fecha_hasta': inputs.StrictDate().run_validation}

    def get(self, request, ranch_id, animal_id):
        stay = actor_stay(request.user, ranch_id, animal_id, P.NUTRITION_READ, section='NUTRITION')
        after = request.query_params.get('fecha_desde')
        before = request.query_params.get('fecha_hasta')
        if after and before and after > before:
            raise ValidationError({'fecha_hasta': 'El período consultado está invertido.'})
        rows = DietAssignment.objects.filter(stay__ranch_id=ranch_id, stay__animal_id=animal_id,
                                              formula__ranch_id=ranch_id).exclude(stay__status='ANNULLED')
        rows = rows.select_related('formula__profile', 'stay__ranch', 'stay__animal', 'created_by', 'superseded_by')
        if after:
            rows = rows.filter(Q(end_date__isnull=True) | Q(end_date__gte=after)).filter(
                Q(stay__exit_date__isnull=True) | Q(stay__exit_date__gte=after)).filter(
                Q(superseded_by__isnull=True) | Q(superseded_by__start_date__gt=after))
        if before:
            rows = rows.filter(start_date__lte=before)
        return self.list_page(services.assignment_list(rows, ranch_today(stay.ranch), request.query_params.get('status')))

    def post(self, request, ranch_id, animal_id):
        values = self.input(inputs.DietAssignmentInput)
        require_access(request.user, ranch_id, P.NUTRITION_READ, section='NUTRITION')
        permission = P.NUTRITION_MANAGE_DRAFT
        try:
            require_access(request.user, ranch_id, permission, section='NUTRITION')
        except PermissionDenied:
            permission = P.NUTRITION_VALIDATE
        return Response(write_operation(request.user, ranch_id, permission, values,
            'DIET_ASSIGNMENT_CREATE', str(animal_id), request_id_for(request),
            lambda ranch: services.request_assignment(request.user, ranch, animal_id, values), section='NUTRITION'), status=201)
