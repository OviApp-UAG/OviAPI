"""Personalized DOC-005 templates; issuance is explicit and authorized."""
from io import BytesIO
from uuid import uuid4
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from rest_framework.exceptions import ValidationError
from rest_framework import serializers
from rest_framework.views import APIView
from apps.accounts.access_policy import PermissionCode
from apps.core.domain import require_access
from apps.ranches.services import lock_ranch
from .models import ImportTemplateOrigin
from .workbook import CAPTURE_SHEETS
from apps.accounts.serializers import StrictSerializer, UUID4Field
from apps.animals.models import EstanciaAnimal, FolioEstancia


class TemplateInput(StrictSerializer):
    animal_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=5000, allow_empty=False)


class ImportTemplateView(APIView):
    @transaction.atomic
    def post(self, request, ranch_id):
        parsed = TemplateInput(data=request.data)
        parsed.is_valid(raise_exception=True)
        require_access(request.user, ranch_id, PermissionCode.DATA_IMPORT)
        ranch = lock_ranch(ranch_id)
        require_access(request.user, ranch_id, PermissionCode.DATA_IMPORT)
        origin = str(uuid4())
        metadata = {"version_plantilla": "1.0", "ranch_id": str(ranch.pk), "fecha_corte": timezone.now().isoformat(),
            "zona_horaria": ranch.timezone, "usuario_exportador": str(request.user.public_id),
            "condicion_copia": "PLANTILLA_VACIA", "origen": origin, "version_conjunto": "1",
            "fuente_srs": "DOC-005", "fuente_datos": "OviApp"}
        workbook = Workbook()
        workbook.remove(workbook.active)
        for name, headers in CAPTURE_SHEETS.items():
            sheet = workbook.create_sheet(name)
            sheet.append(headers)
            sheet.freeze_panes = "A2"
            if name == "Metadatos":
                for key, value in metadata.items():
                    sheet.append([key, value])
                sheet.sheet_state = "veryHidden"
                sheet.protection.sheet = True
        if parsed.validated_data.get("animal_ids"):
            require_access(request.user, ranch_id, PermissionCode.ANIMAL_READ, section="IDENTIFICATION")
            ids = parsed.validated_data["animal_ids"]
            stays = list(EstanciaAnimal.objects.filter(ranch=ranch, animal_id__in=ids, status="OPEN").select_related("animal", "custodian"))
            if len(stays) != len(set(ids)):
                from rest_framework.exceptions import NotFound
                raise NotFound()
            versions = {}
            for stay in stays:
                animal = stay.animal
                folio = FolioEstancia.objects.filter(estancia=stay, status="EFFECTIVE").first()
                row = {"id_oviapp": str(animal.pk), "id_externo": "OVI-" + str(animal.pk), "folio": folio.folio if folio else "",
                    "sexo": "UNDETERMINED" if animal.sex == "UNKNOWN" else animal.sex, "raza_codigo": animal.breed_code,
                    "color_codigo": animal.color_code, "motivo_ingreso": stay.entry_reason, "fecha_ingreso": stay.entry_date,
                    "fecha_nacimiento": animal.birth_date, "edad_anios": animal.estimated_age_years, "edad_meses": animal.estimated_age_months,
                    "fecha_estimacion": animal.estimation_date, "propietario_ref": str(stay.custodian.public_id), "estado_registro": animal.registry_status}
                workbook["Animales"].append([row.get(column) for column in CAPTURE_SHEETS["Animales"]])
                versions[str(animal.pk)] = animal.version
            # Kept server-side; editing hidden cells cannot forge a base version.
            metadata["_resource_versions"] = versions
        workbook.active = workbook.sheetnames.index("Animales")
        workbook.security.lockStructure = True
        stream = BytesIO()
        workbook.save(stream)
        ImportTemplateOrigin.objects.create(ranch=ranch, origin=origin, template_version="1.0", context=metadata)
        response = HttpResponse(stream.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = 'attachment; filename="Plantilla_OviApp_v1.xlsx"'
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response
