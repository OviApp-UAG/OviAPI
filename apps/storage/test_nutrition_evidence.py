from datetime import timedelta
from io import BytesIO
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone
from pypdf import PdfWriter
from rest_framework.exceptions import ValidationError

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.credentials import ProfessionalAccreditation
from apps.core.domain import ranch_today
from apps.nutrition.models import FormulaVersion, NutritionProfileVersion
from apps.ranches.models import Vinculo

from .almacen_memoria import AlmacenMemoria, RUTA
from .models import EvidenceFile, EvidenceLink, NUTRITION_FORMULA_REVIEW, NUTRITION_PROFILE_REVIEW
from .services import nutrition_review_evidence
from .test_evidencias import Escenario, RUTA_ARCHIVOS, cliente_de, crear_cuenta, crear_rancho, png


def pdf_sintetico():
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(output)
    return output.getvalue()


@override_settings(EVIDENCE_STORAGE_BACKEND=RUTA)
class NutritionEvidenceTests(Escenario, TestCase):
    def setUp(self):
        AlmacenMemoria.reiniciar()
        self.owner, self.ranch = crear_rancho()
        self.vet = crear_cuenta('Profesional sintético QA')
        valid_from = timezone.now() - timedelta(days=1)
        Vinculo.objects.create(
            user=self.vet, ranch=self.ranch, scope_type='RANCH', profile='PRIVATE_VET', status='ACTIVE',
            permissions=[p.value for p in PROFILE_CATALOG['1.0']['PRIVATE_VET'].max_permissions],
            valid_from=valid_from,
        )
        self.accreditation = ProfessionalAccreditation.objects.create(
            user=self.vet, ranch=self.ranch, reference='Identificación sintética de prueba',
            verified_by=self.owner, valid_from=valid_from,
        )
        self.client = cliente_de(self.vet)
        self.profile = NutritionProfileVersion.objects.create(
            ranch=self.ranch, name='Perfil sintético QA', species='OVINO', category='ADULT',
            physiological_state='NO_DIAGNOSIS', source='Referencia sintética QA', valid_from=ranch_today(self.ranch),
        )
        self.formula = FormulaVersion.objects.create(ranch=self.ranch, name='Fórmula sintética QA', profile=self.profile)

    def subir_pdf(self, version, purpose, **kwargs):
        return self.subir(pdf_sintetico(), version.pk, purpose, nombre='revision-qa.pdf', tipo='application/pdf', **kwargs)

    def test_upload_binds_each_pdf_to_one_exact_typed_version(self):
        for version, purpose, field in ((self.profile, NUTRITION_PROFILE_REVIEW, 'profile_version'),
                                        (self.formula, NUTRITION_FORMULA_REVIEW, 'formula_version')):
            with self.subTest(field=field):
                file_id, operation_id = uuid4(), uuid4()
                data = {'file_id': file_id, 'operation_id': operation_id}
                response = self.subir_pdf(version, purpose, **data)
                self.assertEqual(response.status_code, 201, response.content)
                self.assertEqual(response.json()['data']['content_type'], 'application/pdf')
                replay = self.subir_pdf(version, purpose, **data)
                self.assertEqual(replay.status_code, 201, replay.content)
                link, = nutrition_review_evidence(self.ranch.pk, version, [file_id])
                self.assertEqual(getattr(link, f'{field}_id'), version.pk)
                self.assertEqual(link.file.stored_sha256, response.json()['data']['sha256'])
                self.assertIsNotNone(link.file.object_version)
                self.assertEqual(EvidenceLink.objects.filter(file_id=file_id).count(), 1)
                download = self.client.post(f'{RUTA_ARCHIVOS}{file_id}/download/', {}, format='json')
                self.assertEqual(download.status_code, 200, download.content)
                self.assertEqual(download['Cache-Control'], 'no-store')

    def test_invalid_document_and_wrong_version_are_rejected(self):
        bad = self.subir(b'%PDF-1.7\nNOT A VALID PDF', self.profile.pk, NUTRITION_PROFILE_REVIEW)
        self.assertEqual(bad.status_code, 400, bad.content)
        image = self.subir(png(), self.profile.pk, NUTRITION_PROFILE_REVIEW)
        self.assertEqual(image.status_code, 415, image.content)
        self.assertFalse(EvidenceLink.objects.exists())
        self.assertEqual(EvidenceFile.objects.filter(status='REJECTED').count(), 2)
        wrong_type = self.subir_pdf(self.profile, NUTRITION_FORMULA_REVIEW)
        self.assertEqual(wrong_type.status_code, 404, wrong_type.content)

        response = self.subir_pdf(self.profile, NUTRITION_PROFILE_REVIEW)
        self.assertEqual(response.status_code, 201, response.content)
        file = EvidenceFile.objects.get(pk=response.json()['data']['id'])
        new_revision = NutritionProfileVersion.objects.create(
            ranch=self.ranch, identity=self.profile.identity, revision=2, name='Revisión sintética QA',
            species='OVINO', category='ADULT', physiological_state='NO_DIAGNOSIS', source='Referencia de ensayo',
            valid_from=self.profile.valid_from,
        )
        with self.assertRaises(ValidationError):
            nutrition_review_evidence(self.ranch.pk, new_revision, [file.pk])
        with self.assertRaises(ValidationError):
            nutrition_review_evidence(self.ranch.pk, self.profile, [file.pk, file.pk])
        replace = self.subir_pdf(self.profile, NUTRITION_PROFILE_REVIEW, extra={
            'replaces_file_id': str(file.pk), 'base_version': '1', 'motivo': 'Intento de reemplazo sintético',
        })
        self.assertEqual(replace.status_code, 400, replace.content)
        self.assertEqual(EvidenceLink.objects.count(), 1)

    def test_read_and_upload_require_current_professional_scope(self):
        response = self.subir_pdf(self.profile, NUTRITION_PROFILE_REVIEW)
        self.assertEqual(response.status_code, 201, response.content)
        file_id = response.json()['data']['id']
        detail = f'{RUTA_ARCHIVOS}{file_id}/'
        owner_client = cliente_de(self.owner)
        foreign_owner, _ = crear_rancho('Rancho B sintético')
        foreign_client = cliente_de(foreign_owner)
        self.assertEqual(owner_client.get(detail).status_code, 403)
        self.assertEqual(foreign_client.get(detail).status_code, 404)
        self.assertEqual(self.subir_pdf(self.profile, NUTRITION_PROFILE_REVIEW, client=foreign_client).status_code, 404)
        self.accreditation.active = False
        self.accreditation.save(update_fields=['active'])
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.assertEqual(self.client.post(f'{detail}download/', {}, format='json').status_code, 403)
        self.assertEqual(self.subir_pdf(self.profile, NUTRITION_PROFILE_REVIEW).status_code, 403)
