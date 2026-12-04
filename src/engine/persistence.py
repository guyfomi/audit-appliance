"""
PersistenceService — écriture atomique dans PostgreSQL.

Écrit en une seule transaction :
  - audit_event (l'événement principal)
  - audit_event_risk_detail (une ligne par règle déclenchée)
  - audit_transaction (upsert)

Garantie : ON CONFLICT (idempotency_key) DO NOTHING → idempotent.
"""
from __future__ import annotations

import json
import logging
import time

from sqlalchemy        import text
from sqlalchemy.ext.asyncio import AsyncSession

from engine.models  import AuditEvent
from monitoring.metrics import db_write_latency

logger = logging.getLogger("audit.engine.persistence")


class PersistenceService:

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def persist(self, event: AuditEvent) -> None:
        """Écrit l'événement et ses détails de risque dans une transaction atomique."""
        t0 = time.monotonic()

        # ── audit_event ───────────────────────────────────────────────────────
        result = await self._session.execute(text("""
            INSERT INTO audit_event (
                event_id, idempotency_key, raw_event_id,
                source_adapter, source_position,
                database_id, schema_name, table_name, operation,
                transaction_id, scn, commit_scn,
                event_time, commit_time,
                primary_key, before_data, after_data, changed_columns,
                db_user_id, app_user, client_identifier,
                application_id, client_ip, hostname, module, action,
                risk_score, risk_level,
                event_hash, previous_event_hash
            ) VALUES (
                :event_id, :idempotency_key, :raw_id,
                :source_adapter, :source_position,
                :database_id, :schema_name, :table_name, :operation,
                :transaction_id, :scn, :commit_scn,
                :event_time, :commit_time,
                :primary_key::jsonb, :before_data::jsonb,
                :after_data::jsonb, :changed_columns,
                :db_user_id, :app_user, :client_identifier,
                :application_id, :client_ip::inet, :hostname, :module, :action,
                :risk_score, :risk_level,
                :event_hash, :previous_event_hash
            )
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
        """), {
            "event_id":           str(event.event_id),
            "idempotency_key":    event.idempotency_key,
            "raw_id":             event.raw_event_id,
            "source_adapter":     event.source_adapter,
            "source_position":    event.source_position,
            "database_id":        event.database_id,
            "schema_name":        event.schema_name,
            "table_name":         event.table_name,
            "operation":          event.operation,
            "transaction_id":     event.transaction_id,
            "scn":                event.scn,
            "commit_scn":         event.commit_scn,
            "event_time":         event.event_time,
            "commit_time":        event.commit_time,
            "primary_key":        json.dumps(event.primary_key, default=str),
            "before_data":        json.dumps(event.before_data, default=str),
            "after_data":         json.dumps(event.after_data,  default=str),
            "changed_columns":    event.changed_columns,
            "db_user_id":         event.db_user_id,
            "app_user":           event.app_user,
            "client_identifier":  event.client_identifier,
            "application_id":     event.application_id,
            "client_ip":          event.client_ip,
            "hostname":           event.hostname,
            "module":             event.module,
            "action":             event.action,
            "risk_score":         event.risk_score,
            "risk_level":         event.risk_level.value,
            "event_hash":         event.event_hash,
            "previous_event_hash": event.previous_event_hash,
        })

        row = result.fetchone()
        if not row:
            # ON CONFLICT DO NOTHING — doublon déjà persisté
            await self._session.rollback()
            return

        db_id = row[0]
        event.db_id = db_id

        # ── audit_event_risk_detail ───────────────────────────────────────────
        for reason in event.risk_reasons:
            await self._session.execute(text("""
                INSERT INTO audit_event_risk_detail
                    (event_id, rule_id, score_contribution, reason)
                VALUES (:eid, :rid, :score, :reason)
                ON CONFLICT DO NOTHING
            """), {
                "eid":   db_id,
                "rid":   reason.rule_id,
                "score": reason.score_contribution,
                "reason": reason.reason[:1000],
            })

        # ── audit_transaction (upsert) ────────────────────────────────────────
        if event.transaction_id:
            await self._session.execute(text("""
                INSERT INTO audit_transaction
                    (transaction_id, database_id, start_time, commit_time,
                     db_user_id, application_id, client_ip,
                     event_count, tables_affected, max_risk_level,
                     duration_ms, is_rollback)
                VALUES
                    (:txn, :db, :start, :commit,
                     :user_id, :app_id, :ip::inet,
                     1, ARRAY[:table]::text[], :risk_level,
                     :duration, FALSE)
                ON CONFLICT (transaction_id) DO UPDATE SET
                    event_count      = audit_transaction.event_count + 1,
                    commit_time      = GREATEST(audit_transaction.commit_time, EXCLUDED.commit_time),
                    tables_affected  = (
                        SELECT ARRAY(SELECT DISTINCT unnest(
                            audit_transaction.tables_affected ||
                            EXCLUDED.tables_affected
                        ))
                    ),
                    max_risk_level   = CASE
                        WHEN EXCLUDED.max_risk_level::text > audit_transaction.max_risk_level::text
                        THEN EXCLUDED.max_risk_level
                        ELSE audit_transaction.max_risk_level
                    END
            """), {
                "txn":        event.transaction_id,
                "db":         event.database_id,
                "start":      event.event_time,
                "commit":     event.commit_time or event.event_time,
                "user_id":    event.db_user_id,
                "app_id":     event.application_id,
                "ip":         event.client_ip,
                "table":      f"{event.schema_name}.{event.table_name}",
                "risk_level": event.risk_level.value,
                "duration":   None,
            })

        # ── Alerte si CRITICAL ou HIGH avec generate_alert ───────────────────
        for reason in event.risk_reasons:
            if reason.rule_id:
                row_alert = await self._session.execute(text("""
                    SELECT generate_alert FROM audit_rule WHERE id = :id LIMIT 1
                """), {"id": reason.rule_id})
                r = row_alert.fetchone()
                if r and r[0]:
                    await self._session.execute(text("""
                        INSERT INTO audit_alert
                            (event_id, rule_id, alert_time, severity,
                             title, description, status)
                        VALUES
                            (:eid, :rid, now(), :sev,
                             :title, :desc, 'OPEN')
                        ON CONFLICT DO NOTHING
                    """), {
                        "eid":   db_id,
                        "rid":   reason.rule_id,
                        "sev":   event.risk_level.value,
                        "title": f"{event.risk_level.value}: {event.operation} on {event.schema_name}.{event.table_name}",
                        "desc":  reason.reason[:500],
                    })

        await self._session.commit()

        db_write_latency.observe(time.monotonic() - t0)
        logger.debug({
            "component": "persistence",
            "message":   "Event persisted",
            "event_id":  db_id,
            "table":     f"{event.schema_name}.{event.table_name}",
            "risk":      event.risk_level.value,
        })
