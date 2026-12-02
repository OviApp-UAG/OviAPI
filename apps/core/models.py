"""Registro compatible de modelos de todos los módulos integrados."""
from apps.animals.models import (FOLIO_PATTERN, Animal, Corral, EstanciaAnimal, Faltante, FolioEstancia, FolioReservation, IdentificadorAnimal, Medicion, normalize_folio, validate_weight)
from apps.associations.models import (Afiliacion, Association, ArchivoAfiliacion, ArchivoAfiliacionQuerySet, ArchivoInmutable, Solicitud)
from apps.auditing.models import (AUDIT_ACTION_REGEX, AUDIT_CHANGE_ACTIONS, AUDIT_CHANGES_SECRET_PATH, AUDIT_CHANGES_SHAPE_PATH, AUDIT_CREATION_ACTIONS, AUDIT_MAX_CHANGES_TEXT, AUDIT_MAX_REASON, AUDIT_MIN_REASON, AUDIT_REASON_REQUIRED_ACTIONS, AUDIT_RESOURCE_TYPE_REGEX, AUDIT_SCOPE_REGEX, AUDIT_SECRET_NAME_REGEX, AUDIT_SYSTEM_RULE_REGEX, Auditoria, AuditoriaInmutable, AuditoriaQuerySet, _jsonb_path_exists, RetentionSuppression, TemporaryArtifact)
from apps.core.base_models import (BaseRegistro)
from apps.ranches.models import (RANCH_LOCATION_FIELDS, Ranch, RanchOwnerInvitation, Vinculo, ranch_match_key)
from apps.reproduction.models import (CriaParto, EventoReproductivo, Gestacion, Parto)
from apps.synchronization.models import (Operacion)
from apps.animals.domain_models import (ExternalAncestor, Parentage, AnimalFact, ReproductiveAssessment, ParentageChangeRequest, AnimalCatalogValue)
from apps.reproduction.reservation_models import (BirthReservation, BirthReview)
from apps.health.models import (HealthProduct, HealthApplication, WithdrawalAlert, WithdrawalAcknowledgement)
from apps.nutrition.models import (DietAssignment, IngredientVersion, NutritionProfileVersion, FormulaVersion, FormulaComponent, FormulaEvaluation)
from apps.nutrition.approval_models import (NutritionReview, NutritionReviewEvidence)
from apps.storage.models import (EvidenceFile, EvidenceLink)
from apps.animals.movement_models import (TransferCorrection, TransferProposal, TransferProposalMember)
from apps.animals.capture_models import (WeightMilestone, WeightCapture, CorralAssignment)
from apps.health.batch_models import (TreatmentBatch, TreatmentBatchMember)
from apps.finances.models import (FinancialPeriod, FinancialEntry, FinancialPayment, FinancialCostAllocation, FinancialPeriodClosure)
from apps.associations.member_models import (InstitutionalInvitation)
from apps.imports.models import ImportAppliedIdentity, ImportBirthEvidence, ImportSimulation, ImportTemplateOrigin, ImportUnit
from apps.reports.models import (DataExport, DataExportPart)
from apps.reproduction.correction_models import AnimalConsolidationRequest, AnimalIdentityAlias, BirthCorrectionRequest
from apps.commercial.models import Offer
from apps.animals.weaning_config_models import WeaningAlertAcknowledgement, WeaningDetail, WeaningExpectation, WeaningPreview, WeaningReference
from apps.animals.identifier_request_models import IdentifierRequest
from apps.health.death_models import DeathCorrectionRequest
from apps.synchronization.download_models import OfflineDownload, OfflineDownloadPart
