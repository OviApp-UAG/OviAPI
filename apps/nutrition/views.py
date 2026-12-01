from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from apps.accounts.access_policy import PermissionCode as P
from apps.core.domain import DomainAPIView, write_operation, require_access, PositiveInteger, query_positive_integer
from apps.core.responses import request_id_for
from . import serializers as inputs
from . import services
from .models import IngredientVersion, FormulaVersion, NutritionProfileVersion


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
        rows = NutritionProfileVersion.objects.filter(ranch_id=ranch_id).order_by('name', 'revision')
        if 'categoria' in request.query_params:
            rows = rows.filter(category=request.query_params['categoria'])
        if 'status' in request.query_params:
            rows = rows.filter(status=request.query_params['status'])
        return self.list_page([{**services.profile_domain(row), 'nombre': row.name, 'status': row.status} for row in rows])

    def post(self, request, ranch_id):
        values = self.input(inputs.ProfileInput)
        return Response(write_operation(request.user, ranch_id, P.NUTRITION_VALIDATE, values,
            'NUTRITION_PROFILE_CREATE', str(ranch_id), request_id_for(request),
            lambda ranch: services.create_profile(request.user, ranch, values), section='NUTRITION'), status=201)


class FormulasView(DomainAPIView):
    filters = {'nombre': inputs.StrictCharField(max_length=120).run_validation,
               'status': inputs.StrictCharField(max_length=20).run_validation, 'perfil_id': inputs.UUID4Field().run_validation,
               'version': query_positive_integer}
    def get(self, request, ranch_id, formula_id=None):
        require_access(request.user, ranch_id, P.NUTRITION_READ, section='NUTRITION')
        if formula_id:
            rows = FormulaVersion.objects.filter(ranch_id=ranch_id, identity=formula_id)
            if 'version' in request.query_params:
                rows = rows.filter(revision=int(request.query_params['version']))
            row = rows.order_by('-revision').first()
            if row is None:
                raise NotFound()
            return Response(services.formula_data(row, include_names=True))
        rows = FormulaVersion.objects.filter(ranch_id=ranch_id).order_by('name', 'revision')
        if 'nombre' in request.query_params:
            rows = rows.filter(name__icontains=request.query_params['nombre'])
        if 'status' in request.query_params:
            rows = rows.filter(status=request.query_params['status'])
        if 'perfil_id' in request.query_params:
            rows = rows.filter(profile__identity=request.query_params['perfil_id'])
        return self.list_page([services.formula_data(row, include_names=True) for row in rows])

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


class FormulaDetailView(FormulasView):
    http_method_names = ['get', 'head', 'options']
