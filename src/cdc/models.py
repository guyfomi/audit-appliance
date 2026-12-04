"""
Modèles CDC — format normalisé d'un événement de changement Oracle.
Ces classes sont le contrat entre les adaptateurs CDC et le moteur d'audit.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime    import datetime, UTC
from enum        import Enum
from typing      import Any, Optional


class DMLOperation(str, Enum):
    INSERT   = "INSERT"
    UPDATE   = "UPDATE"
    DELETE   = "DELETE"
    TRUNCATE = "TRUNCATE"
    DDL      = "DDL"


class ValueSource(str, Enum):
    CAPTURED      = "CAPTURED"       # valeur lue depuis les REDO logs
    RECONSTRUCTED = "RECONSTRUCTED"  # valeur reconstruite (supplemental logging partiel)
    UNAVAILABLE   = "UNAVAILABLE"    # valeur non disponible (LOB, type non supporté)


@dataclass
class ColumnValue:
    value:  Any
    source: ValueSource = ValueSource.CAPTURED

    def __eq__(self, other):
        if isinstance(other, ColumnValue):
            return self.value == other.value
        return self.value == other


@dataclass
class CDCEvent:
    """
    Représentation normalisée d'un événement Oracle capturé par le CDC.
    Format unique quelle que soit la source (SynchDB, OLR, Debezium…).
    """
    # ── Identité ──────────────────────────────────────────────────────────────
    event_id:         str              # UUID côté adapter
    source_adapter:   str              # "synchdb" | "openlogreplicator" | "mock"
    source_position:  str              # SCN Oracle ou position opaque

    # ── Localisation Oracle ───────────────────────────────────────────────────
    database:         str              # nom de la base Oracle
    schema:           str              # schéma (owner)
    table:            str              # nom de la table

    # ── Opération ─────────────────────────────────────────────────────────────
    operation:        DMLOperation

    # ── Transaction ───────────────────────────────────────────────────────────
    transaction_id:   Optional[str]   # ex: "8.23.918273"
    scn:              Optional[int]   # System Change Number
    commit_scn:       Optional[int]
    event_time:       datetime         # heure de l'opération
    commit_time:      Optional[datetime]

    # ── Données ───────────────────────────────────────────────────────────────
    primary_key:      dict[str, Any]
    before:           dict[str, ColumnValue]  # valeurs AVANT la modification
    after:            dict[str, ColumnValue]  # valeurs APRÈS la modification

    # ── Contexte session Oracle (optionnel selon la source) ───────────────────
    db_user:          Optional[str] = None
    client_identifier: Optional[str] = None
    module:           Optional[str] = None
    action:           Optional[str] = None
    client_ip:        Optional[str] = None
    hostname:         Optional[str] = None

    # ── Champs calculés ───────────────────────────────────────────────────────
    extra:            dict[str, Any] = field(default_factory=dict)

    # Clé d'idempotence — calculée automatiquement
    idempotency_key:  str = field(default="", init=False)

    def __post_init__(self):
        if not self.idempotency_key:
            self.idempotency_key = self._compute_idempotency_key()

    def _compute_idempotency_key(self) -> str:
        """
        SHA-256(source_adapter | database | transaction_id | scn |
                schema | table | json(primary_key) | operation)
        Déterministe et invariant pour le même événement Oracle.
        """
        composite = "|".join([
            self.source_adapter,
            self.database,
            self.transaction_id or "",
            str(self.scn or 0),
            self.schema,
            self.table,
            json.dumps(self.primary_key, sort_keys=True, default=str),
            self.operation.value,
        ])
        return hashlib.sha256(composite.encode("utf-8")).hexdigest()

    @property
    def changed_columns(self) -> list[str]:
        """Colonnes dont la valeur a changé entre before et after."""
        if self.operation == DMLOperation.INSERT:
            return [k for k, v in self.after.items()
                    if v.source != ValueSource.UNAVAILABLE]
        if self.operation == DMLOperation.DELETE:
            return []
        changed = []
        all_cols = set(self.before.keys()) | set(self.after.keys())
        for col in all_cols:
            bv = self.before.get(col)
            av = self.after.get(col)
            bval = bv.value if bv else None
            aval = av.value if av else None
            if bval != aval:
                changed.append(col)
        return changed
