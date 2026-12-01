"""Registro de modelos de la etiqueta histórica core.

Las definiciones viven en su dominio. Este módulo mantiene compatibilidad con
las migraciones, dependencias y consumidores históricos de core.models.
"""

from apps.animals.models import (
    FOLIO_PATTERN, Animal, Corral, EstanciaAnimal, Faltante, FolioEstancia, IdentificadorAnimal, Medicion,
    normalize_folio, validate_weight,
)
from apps.associations.models import Afiliacion, Association
from apps.auditing.models import (
    AUDIT_ACTION_REGEX, AUDIT_CHANGE_ACTIONS, AUDIT_CHANGES_SECRET_PATH, AUDIT_CHANGES_SHAPE_PATH,
    AUDIT_CREATION_ACTIONS, AUDIT_MAX_CHANGES_TEXT, AUDIT_MAX_REASON, AUDIT_MIN_REASON,
    AUDIT_REASON_REQUIRED_ACTIONS, AUDIT_RESOURCE_TYPE_REGEX, AUDIT_SCOPE_REGEX, AUDIT_SECRET_NAME_REGEX,
    AUDIT_SYSTEM_RULE_REGEX, Auditoria, AuditoriaInmutable, AuditoriaQuerySet, _jsonb_path_exists,
)
from apps.core.base_models import BaseRegistro
from apps.ranches.models import RANCH_LOCATION_FIELDS, Ranch, RanchOwnerInvitation, Vinculo, ranch_match_key
from apps.reproduction.models import CriaParto, EventoReproductivo, Gestacion, Parto
from apps.synchronization.models import Operacion
from apps.animals.domain_models import ExternalAncestor, Parentage, AnimalFact, ReproductiveAssessment, ParentageChangeRequest, AnimalCatalogValue
from apps.reproduction.reservation_models import BirthReservation, BirthReview
from apps.reproduction.correction_models import AnimalConsolidationRequest, AnimalIdentityAlias
from apps.health.models import HealthProduct, HealthApplication, WithdrawalAlert, WithdrawalAcknowledgement
from apps.nutrition.models import IngredientVersion, NutritionProfileVersion, FormulaVersion, FormulaComponent, FormulaEvaluation
from apps.storage.models import EvidenceFile, EvidenceLink
from apps.animals.movement_models import TransferProposal, TransferProposalMember
from apps.finances.models import (FinancialCostAllocation, FinancialEntry, FinancialPayment, FinancialPeriod,
                                 FinancialPeriodClosure)
