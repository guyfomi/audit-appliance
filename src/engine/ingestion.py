"""
IngestionService — première étape du pipeline.

Écrit immédiatement chaque CDCEvent dans audit_raw_event AVANT
tout traitement. Garantit qu'aucun événement n'est perdu même si
les étapes suivantes échouent.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, UTC

from sqlalchemy        import text
from sqlalchemy.ext.asyncio import AsyncSession

from cdc.models import CDCEvent

logger = logging.getLogger("audit.engine.ingestion")


class IngestionService:

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def ingest(self, event: CDCEvent) -> int:
        """
        Écrit l'événement brut et retourne son ID PostgreSQL.
        Idempotent via ON CONFLICT DO NOTHING sur idempotency_key.
        """
        payload = {
            "event_id":        event.event_id,
            "operation":       event.operation.value,
            "database":        event.database,
            "schema":          event.schema,
            "table":           event.table,
            "transaction_id":  event.transaction_id,
            "scn":             event.scn,
            "commit_scn":      event.commit_scn,
            "event_time":      event.event_time.isoformat(),
            "commit_time":     event.commit_time.isoformat() if event.commit_time else None,
            "primary_key":     event.primary_key,
            "before":          {k: {"value": v.value, "source": v.source.value}
                                for k, v in event.before.items()},
            "after":           {k: {"value": v.value, "source": v.source.value}
                                for k, v in event.after.items()},
            "db_user":         event.db_user,
            "client_identifier": event.client_identifier,
            "module":          event.module,
            "action":          event.action,
            "client_ip":       event.client_ip,
            "hostname":        event.hostname,
        }

        result = await self._session.execute(text("""
            INSERT INTO audit_raw_event
                (received_at, source_adapter, source_position,
                 payload, payload_hash, processing_status)
            VALUES
                (now(), :adapter, :position,
                 :payload::jsonb, :hash, 'PENDING')
            ON CONFLICT (payload_hash) DO UPDATE
                SET processing_status = audit_raw_event.processing_status
            RETURNING id
        """), {
            "adapter":  event.source_adapter,
            "position": event.source_position,
            "payload":  json.dumps(payload, default=str),
            "hash":     event.idempotency_key,
        })
        await self._session.commit()

        row = result.fetchone()
        return row[0] if row else 0

    async def mark_failed(self, event: CDCEvent, error: str) -> None:
        """Marque l'événement brut comme échoué pour investigation."""
        await self._session.execute(text("""
            UPDATE audit_raw_event
            SET processing_status = 'FAILED',
                error_message      = :error,
                processed_at       = now()
            WHERE payload_hash = :hash
        """), {"hash": event.idempotency_key, "error": error[:2000]})
        await self._session.commit()

    async def mark_processed(self, raw_id: int) -> None:
        await self._session.execute(text("""
            UPDATE audit_raw_event
            SET processing_status = 'PROCESSED',
                processed_at       = now()
            WHERE id = :id
        """), {"id": raw_id})
        await self._session.commit()

    async def mark_duplicate(self, raw_id: int) -> None:
        await self._session.execute(text("""
            UPDATE audit_raw_event
            SET processing_status = 'DUPLICATE',
                processed_at       = now()
            WHERE id = :id
        """), {"id": raw_id})
        await self._session.commit()
