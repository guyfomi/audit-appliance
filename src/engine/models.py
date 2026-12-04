"""
Modèles de données internes au moteur d'audit.
Distincts des modèles CDC (CDCEvent) et des modèles API (schemas Pydantic).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime    import datetime
from enum        import Enum
from typing      import Any, Optional


class RiskLevel(str, Enum):
    LOW      = "LOW"
    MEDIUM   = "MEDIUM"
    HIGH     = "HIGH"
    CRITICAL = "CRITICAL"


@dataclass
class RiskReason:
    rule_id:            int
    rule_name:          str
    score_contribution: int
    reason:             str


@dataclass
class AuditEvent:
    """
    Représentation interne d'un événement d'audit après normalisation.
    C'est l'objet qui circule entre les étapes du pipeline.
    Il est créé par NormalizationService et enrichi par les étapes suivantes.
    """
    # ── Identité ──────────────────────────────────────────────────────────────
    event_id:         uuid.UUID
    raw_event_id:     int             # FK → audit_raw_event.id
    idempotency_key:  str             # SHA-256 composite

    # ── Source CDC ────────────────────────────────────────────────────────────
    source_adapter:   str
    source_position:  str             # SCN ou position opaque

    # ── Localisation ─────────────────────────────────────────────────────────
    database_id:      int
    database_name:    str
    schema_name:      str
    table_name:       str
    operation:        str             # DMLOperation.value

    # ── Transaction Oracle ────────────────────────────────────────────────────
    transaction_id:   Optional[str]
    scn:              Optional[int]
    commit_scn:       Optional[int]
    event_time:       datetime
    commit_time:      Optional[datetime]

    # ── Données ───────────────────────────────────────────────────────────────
    primary_key:      dict[str, Any]
    before_data:      dict[str, Any]   # valeurs après masquage
    after_data:       dict[str, Any]   # valeurs après masquage
    changed_columns:  list[str]

    # ── Identité utilisateur ──────────────────────────────────────────────────
    db_user_id:       Optional[int]    # FK → audit_db_user.id  (posé par EnrichmentService)
    db_username:      Optional[str]
    app_user:         Optional[str]
    client_identifier: Optional[str]
    application_id:   Optional[int]    # FK → audit_application.id
    application_name: Optional[str]
    client_ip:        Optional[str]
    hostname:         Optional[str]
    module:           Optional[str]
    action:           Optional[str]

    # ── Risque (posé par RiskEngine) ──────────────────────────────────────────
    risk_score:       int        = 0
    risk_level:       RiskLevel  = RiskLevel.LOW
    risk_reasons:     list[RiskReason] = field(default_factory=list)

    # ── Intégrité (posé par IntegrityEngine) ─────────────────────────────────
    event_hash:           str           = ""
    previous_event_hash:  Optional[str] = None

    # ── ID PostgreSQL (posé par PersistenceService) ───────────────────────────
    db_id: Optional[int] = None
