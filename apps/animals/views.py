from datetime import date
from django.db import transaction
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from apps.accounts.access_policy import PermissionCode
from apps.core.domain import DomainAPIView, actor_stay, metadata, ranch_today, require_access, write_operation, evidence_for
from apps.core.pagination import StrictPageNumberPagination
from apps.core.responses import request_id_for
from apps.ranches.models import Ranch
from apps.ranches.services import audit_snapshot
from . import serializers as inputs
from .domain_models import ExternalAncestor
from .models import normalize_folio
from .movement_models import TransferProposalMember
from .parentage import genealogy
from .projections import inventory_rows, permitted_detail, detail_visibility
from .inventario import reconcile


class GenealogyView(DomainAPIView):
    def get(self, request, ranch_id, animal_id):
        return Response(genealogy(request.user, ranch_id, animal_id))


class AnimalCatalogView(DomainAPIView):
    filters = {'kind': inputs.serializers.ChoiceField(choices=['BREED', 'COLOR']).run_validation,
               'version': inputs.StrictCharField(max_length=20).run_validation}

    def get(self, request):
        from .domain_models import AnimalCatalogValue
        rows = AnimalCatalogValue.objects.filter(active=True)
        for field in self.filters:
            if field in request.query_params:
                rows = rows.filter(**{field: request.query_params[field]})
        return Response([{'kind': row.kind, 'code': row.code, 'version': row.version, 'label': row.label}
                         for row in rows.order_by('kind', 'code', 'version')])


class ExternalAncestorView(DomainAPIView):
    def post(self, request, ranch_id):
        values = self.input(inputs.ExternalInput)
        def create(ranch):
            row = ExternalAncestor.objects.create(**metadata(request.user), ranch=ranch,
                name=values['nombre_o_identificador'], issuer=values.get('emisor', ''),
                folio=values.get('folio', ''), sex=values['sexo'])
            row.evidence.set(evidence_for(ranch.pk, values.get('evidence_ids', []), ['FILIATION', 'CORRECTION']))
            return row, {'id': str(row.pk), 'version': row.version, **{k: v for k, v in values.items() if k != 'operation_id'}}
        return Response(write_operation(request.user, ranch_id, PermissionCode.ANIMAL_EDIT_DIRECT, values,
            'EXTERNAL_ANCESTOR_CREATE', str(ranch_id), request_id_for(request), create, section='FILIATION'), status=201)


class CompletionView(DomainAPIView):
    def post(self, request, ranch_id, animal_id):
        from .completion import complete_record
        values = self.input(inputs.CompletionInput)
        result = complete_record(request.user, ranch_id, animal_id, values, request_id_for(request))
        return Response(result, status=201 if result.get('status') == 'PENDING' else 200)


class InventoryView(DomainAPIView):
    filters = {key: field.run_validation for key, field in inputs.AnimalFilters().fields.items()}

    def get(self, request, ranch_id):
        require_access(request.user, ranch_id, PermissionCode.ANIMAL_READ, section='INVENTORY')
        ranch = Ranch.objects.get(pk=ranch_id)
        parsed = inputs.AnimalFilters(data={k: v for k, v in request.query_params.items() if k not in ('page', 'page_size', 'ordering')})
        parsed.is_valid(raise_exception=True)
        values = dict(parsed.validated_data)
        cut = values.pop('fecha_corte', ranch_today(ranch))
        start = values.pop('fecha_desde', cut.replace(day=1))
        end = values.pop('fecha_hasta', cut)
        if start > end or end > cut:
            raise ValidationError({'fecha_hasta': 'El periodo debe estar contenido en el corte.'})
        rows, details, summary = inventory_rows(request.user, ranch_id, cut, values)
        summary['conciliacion'] = reconcile(rows, str(ranch_id), start, end, {k: str(v) if k == 'corral_id' else v for k, v in values.items()})
        summary['dimensiones'] = {'provisionales': len(summary['provisionales']), 'extraviados': len(summary['extraviados'])}
        visibility = detail_visibility(request.user, ranch_id)
        for field in ('sexo', 'raza_codigo', 'etapa', 'corral_id', 'estado_registro', 'condicion'):
            if field == 'condicion' and 'REPRODUCTION' not in visibility:
                continue
            groups = {}
            for identity in summary['animales']:
                data = details[identity]
                value = data['etapa']['etapa'] if field == 'etapa' else data['gestacion'] if field == 'condicion' else data[field]
                groups.setdefault(value, []).append(identity)
            summary['dimensiones'][field] = [{'valor': value, 'total': len(identities), 'animales': identities}
                                            for value, identities in sorted(groups.items(), key=lambda item: str(item[0]))]
        return Response(summary)


class AnimalCollectionView(InventoryView):
    ordering = {'created_at': 'created_at', 'folio': 'folio', 'fecha_nacimiento': 'fecha_nacimiento',
                'fecha_ingreso': 'fecha_ingreso'}

    def post(self, request, ranch_id):
        from .registration import register_purchase
        values = self.input(inputs.AnimalPurchaseInput)
        return Response(write_operation(request.user, ranch_id, PermissionCode.ANIMAL_CAPTURE, values,
            'ANIMAL_PURCHASE', str(ranch_id), request_id_for(request),
            lambda ranch: register_purchase(request.user, ranch, values)), status=201)

    def get(self, request, ranch_id):
        require_access(request.user, ranch_id, PermissionCode.ANIMAL_READ, section='INVENTORY')
        ranch = Ranch.objects.get(pk=ranch_id)
        parsed = inputs.AnimalFilters(data={k: v for k, v in request.query_params.items() if k not in ('page', 'page_size', 'ordering')})
        parsed.is_valid(raise_exception=True)
        values = dict(parsed.validated_data)
        cut = values.pop('fecha_corte', ranch_today(ranch))
        values.pop('fecha_desde', None)
        values.pop('fecha_hasta', None)
        _, details, summary = inventory_rows(request.user, ranch_id, cut, values)
        visibility = detail_visibility(request.user, ranch_id)
        rows = [permitted_detail(request.user, ranch_id, details[identity], visibility) for identity in summary['animales']]
        ordering = request.query_params.get('ordering', 'folio')
        field = self.ordering.get(ordering.lstrip('-'), 'folio')
        present = [row for row in rows if row[field] is not None]
        missing = [row for row in rows if row[field] is None]
        present.sort(key=lambda row: normalize_folio(row['folio']) if field == 'folio' else row[field],
                     reverse=ordering.startswith('-'))
        # El inventario entrega IDs ascendentes y el ordenamiento estable conserva el desempate.
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(present + missing, request, view=self)
        response = paginator.get_paginated_response(page)
        response.data['meta']['fecha_corte'] = cut.isoformat()
        return response


class AnimalDetailView(DomainAPIView):
    def patch(self, request, ranch_id, animal_id):
        from .editing import edit_animal
        values = self.input(inputs.AnimalEditInput)
        result = edit_animal(request.user, ranch_id, animal_id, values, request_id_for(request))
        if isinstance(result, dict):
            result = permitted_detail(request.user, ranch_id, result)
        return Response(result)

    def get(self, request, ranch_id, animal_id):
        from .completion import ficha_detail
        stay = actor_stay(request.user, ranch_id, animal_id, PermissionCode.ANIMAL_READ)
        if TransferProposalMember.objects.filter(origin_stay=stay, destination_folio__isnull=False).exists():
            raise NotFound()
        return Response(ficha_detail(request.user, ranch_id, stay))
