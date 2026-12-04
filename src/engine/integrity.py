"""
IntegrityEngine — calcule et maintient la chaîne SHA-256 par table.

event_hash = SHA256(canonical_json + previous_event_hash)

La chaîne est maintenue par triplet (database_id, schema_name, table_name).
Des checkpoints sont créés tous les N événements.
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from datetime    import datetime, UTC
from typing      import Optional

from sqlalchemy        import text
from sqlalchemy.ext.asyncio import AsyncSession

from engine.models import AuditEvent

logger = logging.getLogger("audit.engine.integrity")

GENESIS = "GENESIS"


class IntegrityEngine:

    def __init__(self, session: AsyncSession, checkpoint_every_n: int = 1000) -> None:
        self._session          = session
        self._checkpoint_every = checkpoint_every_n
        # Clé : (database_id, schema_name, table_name) → (last_hash, event_count)
        self._chain_state: dict[tuple, tuple[str, int]] = {}

    async def compute_hash(self, event: AuditEvent) -> None:
        """Calcule event_hash et met à jour la chaîne."""
        key = (event.database_id, event.schema_name, event.table_name)

        # Charger le dernier état depuis PostgreSQL si absent du cache
        if key not in self._chain_state:
            prev_hash, count = await self._load_chain_state(key)
            self._chain_state[key] = (prev_hash, count)

        prev_hash, count = self._chain_state[key]

        # Calculer le hash canonique
        canonical = _build_canonical(event)
        event_hash = hashlib.sha256(
            (canonical + prev_hash).encode("utf-8")
        ).hexdigest()

        event.event_hash          = event_hash
        event.previous_event_hash = prev_hash if prev_hash != GENESIS else None

        # Mettre à jour l'état local
        count += 1
        self._chain_state[key] = (event_hash, count)

        # Checkpoint périodique
        if count % self._checkpoint_every == 0:
            await self._save_checkpoint(event, event_hash, count)

    async def _load_chain_state(self, key: tuple) -> tuple[str, int]:
        db_id, schema, table = key
        row = await self._session.execute(text("""
            SELECT last_event_hash, event_count
            FROM audit_integrity_checkpoint
            WHERE database_id = :db AND schema_name = :s AND table_name = :t
            ORDER BY checkpoint_time DESC LIMIT 1
        """), {"db": db_id, "s": schema, "t": table})
        r = row.fetchone()
        if r and r[0]:
            return r[0], int(r[1] or 0)
        return GENESIS, 0

    async def _save_checkpoint(
        self, event: AuditEvent, last_hash: str, count: int
    ) -> None:
        await self._session.execute(text("""
            INSERT INTO audit_integrity_checkpoint
                (database_id, schema_name, table_name, checkpoint_time,
                 last_event_id, last_event_hash, event_count, verified_ok)
            VALUES
                (:db, :s, :t, now(), :eid, :hash, :count, TRUE)
        """), {
            "db":    event.database_id,
            "s":     event.schema_name,
            "t":     event.table_name,
            "eid":   event.db_id,
            "hash":  last_hash,
            "count": count,
        })
        await self._session.commit()


def _build_canonical(event: AuditEvent) -> str:
    """Construit la représentation canonique déterministe d'un événement."""
    return json.dumps({
        "event_id":       str(event.event_id),
        "database_id":    event.database_id,
        "schema_name":    event.schema_name,
        "table_name":     event.table_name,
        "operation":      event.operation,
        "transaction_id": event.transaction_id,
        "scn":            event.scn,
        "event_time":     event.event_time.isoformat(),
        "primary_key":    event.primary_key,
        "before_data":    event.before_data,
        "after_data":     event.after_data,
        "db_username":    event.db_username,
        "client_ip":      event.client_ip,
    }, sort_keys=True, default=str)
