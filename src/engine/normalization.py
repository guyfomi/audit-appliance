"""
NormalizationService — traduit CDCEvent en AuditEvent interne.

Responsabilités :
- Résolution du database_id (audit_database)
- Application des politiques de masquage par colonne
- Calcul de changed_columns (colonnes dont la valeur a changé)
- Construction de before_data / after_data (dicts Python simples)
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cdc.models    import CDCEvent, ValueSource
from engine.models import AuditEvent, RiskLevel

logger = logging.getLogger("audit.engine.normalization")

# Cache en mémoire : (database_name) → database_id
_DB_ID_CACHE:     dict[str, int]              = {}
# Cache masquage : (database_id, schema, table, column) → policy
_MASK_CACHE:      dict[tuple, str]            = {}
_MASK_CACHE_SIZE  = 10_000


class NormalizationService:

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def normalize(self, event: CDCEvent, raw_id: int) -> Optional[AuditEvent]:
        """Convertit un CDCEvent en AuditEvent. Retourne None si la table est filtrée."""
        # Résoudre database_id
        db_id = await self._resolve_database_id(event.database)
        if db_id is None:
            logger.warning({
                "component": "normalization",
                "message":   f"Database not found: {event.database}",
            })
            return None

        # Vérifier que la table est configurée
        table_config = await self._get_table_config(db_id, event.schema, event.table)
        if table_config is None:
            # Table non configurée — créer automatiquement avec defaults
            await self._auto_register_table(db_id, event.schema, event.table)

        # Charger les politiques de masquage pour cette table
        mask_policies = await self._load_mask_policies(db_id, event.schema, event.table)

        # Construire before_data / after_data avec masquage
        before_data = self._build_data_dict(event.before, mask_policies)
        after_data  = self._build_data_dict(event.after,  mask_policies)

        # Colonnes modifiées (uniquement pour UPDATE)
        changed_columns = _compute_changed_columns(
            event.before, event.after, event.operation.value
        )

        return AuditEvent(
            event_id         = uuid.UUID(str(event.event_id)) if isinstance(event.event_id, str)
                               else event.event_id,
            raw_event_id     = raw_id,
            idempotency_key  = event.idempotency_key,
            source_adapter   = event.source_adapter,
            source_position  = event.source_position,
            database_id      = db_id,
            database_name    = event.database,
            schema_name      = event.schema,
            table_name       = event.table,
            operation        = event.operation.value,
            transaction_id   = event.transaction_id,
            scn              = event.scn,
            commit_scn       = event.commit_scn,
            event_time       = event.event_time,
            commit_time      = event.commit_time,
            primary_key      = event.primary_key,
            before_data      = before_data,
            after_data       = after_data,
            changed_columns  = changed_columns,
            db_user_id       = None,
            db_username      = event.db_user,
            app_user         = event.client_identifier,
            client_identifier = event.client_identifier,
            application_id   = None,
            application_name = event.module,
            client_ip        = event.client_ip,
            hostname         = event.hostname,
            module           = event.module,
            action           = event.action,
        )

    # ── Helpers privés ────────────────────────────────────────────────────────

    async def _resolve_database_id(self, database_name: str) -> Optional[int]:
        if database_name in _DB_ID_CACHE:
            return _DB_ID_CACHE[database_name]

        row = await self._session.execute(text("""
            SELECT id FROM audit_database WHERE name = :name AND is_active = TRUE LIMIT 1
        """), {"name": database_name})
        r = row.fetchone()
        if r:
            _DB_ID_CACHE[database_name] = r[0]
            return r[0]

        # Auto-créer la base si absente
        result = await self._session.execute(text("""
            INSERT INTO audit_database (name, host, port, service_name, is_active)
            VALUES (:name, 'unknown', 1521, :name, TRUE)
            ON CONFLICT (name) DO UPDATE SET is_active = TRUE
            RETURNING id
        """), {"name": database_name})
        await self._session.commit()
        r = result.fetchone()
        if r:
            _DB_ID_CACHE[database_name] = r[0]
            return r[0]
        return None

    async def _get_table_config(self, db_id: int, schema: str, table: str):
        row = await self._session.execute(text("""
            SELECT id, is_sensitive FROM audit_table_config
            WHERE database_id = :db AND schema_name = :s AND table_name = :t LIMIT 1
        """), {"db": db_id, "s": schema, "t": table})
        return row.fetchone()

    async def _auto_register_table(self, db_id: int, schema: str, table: str) -> None:
        await self._session.execute(text("""
            INSERT INTO audit_table_config
                (database_id, schema_name, table_name, is_active, is_sensitive)
            VALUES (:db, :s, :t, TRUE, FALSE)
            ON CONFLICT (database_id, schema_name, table_name) DO NOTHING
        """), {"db": db_id, "s": schema, "t": table})
        await self._session.commit()

    async def _load_mask_policies(
        self, db_id: int, schema: str, table: str
    ) -> dict[str, str]:
        """Charge les politiques de masquage pour une table. Résultat mis en cache."""
        cache_key = (db_id, schema, table)

        # Chercher dans le cache global
        result = {
            col: policy
            for (d, s, t, col), policy in _MASK_CACHE.items()
            if (d, s, t) == cache_key
        }
        if result:
            return result

        rows = await self._session.execute(text("""
            SELECT cc.column_name, cc.mask_policy
            FROM audit_column_config cc
            JOIN audit_table_config tc ON cc.table_config_id = tc.id
            WHERE tc.database_id = :db
              AND tc.schema_name = :s
              AND tc.table_name  = :t
              AND cc.mask_policy != 'NONE'
        """), {"db": db_id, "s": schema, "t": table})

        policies: dict[str, str] = {}
        for row in rows.fetchall():
            col, policy = row[0].upper(), row[1]
            policies[col] = policy
            if len(_MASK_CACHE) < _MASK_CACHE_SIZE:
                _MASK_CACHE[(db_id, schema, table, col)] = policy

        return policies

    def _build_data_dict(
        self,
        col_values: dict,
        mask_policies: dict[str, str],
    ) -> dict[str, Any]:
        """Construit un dict Python depuis des ColumnValues en appliquant le masquage."""
        result: dict[str, Any] = {}
        for col_name, col_val in col_values.items():
            col_upper = col_name.upper()
            if col_val.source == ValueSource.UNAVAILABLE:
                result[col_name] = None   # jamais inventer la valeur
            else:
                raw_val = col_val.value
                policy  = mask_policies.get(col_upper)
                result[col_name] = _apply_mask(raw_val, policy) if policy else raw_val
        return result


# ── Fonctions utilitaires (testables séparément) ──────────────────────────────

def _apply_mask(value: Any, policy: Optional[str]) -> Any:
    """Applique une politique de masquage à une valeur."""
    if value is None or not policy:
        return value

    policy = policy.upper()

    if policy == "FULL":
        return "***"

    if policy == "PARTIAL":
        s = str(value)
        if len(s) <= 4:
            return "*" * len(s)
        keep  = max(1, len(s) // 4)
        stars = "*" * (len(s) - keep * 2)
        return f"{s[:keep]}{stars}{s[-keep:]}"

    if policy == "HASH":
        h = hashlib.sha256(str(value).encode()).hexdigest()[:16]
        return f"hash:{h}"

    if policy == "REDACT":
        return "[REDACTED]"

    return value   # NONE ou inconnu → valeur en clair


def _compute_changed_columns(before: dict, after: dict, operation: str) -> list[str]:
    """Retourne la liste des colonnes dont la valeur a changé entre before et after."""
    if operation == "INSERT":
        return [k for k, v in after.items() if v.source != ValueSource.UNAVAILABLE]

    if operation == "DELETE":
        return []

    changed = []
    all_cols = set(before.keys()) | set(after.keys())
    for col in all_cols:
        bv = before.get(col)
        av = after.get(col)
        if bv is None and av is None:
            continue
        bval = bv.value if bv else None
        aval = av.value if av else None
        if bval != aval:
            changed.append(col)
    return changed
