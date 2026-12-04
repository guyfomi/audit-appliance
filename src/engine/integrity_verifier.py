"""
IntegrityVerifier — vérifie la chaîne SHA-256 d'une table complète.
Utilisé par l'API POST /integrity/verify et le timer audit-integrity.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime    import datetime
from typing      import Optional

from sqlalchemy        import text
from sqlalchemy.ext.asyncio import AsyncSession

from engine.integrity import _build_canonical, GENESIS

logger = logging.getLogger("audit.engine.integrity_verifier")
BATCH_SIZE = 5000


@dataclass
class VerifyResult:
    ok:             bool
    events_checked: int
    error_at_id:    Optional[int]
    error_message:  Optional[str]
    duration_ms:    int


class IntegrityVerifier:

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def verify_table(
        self,
        database_id: int,
        schema:      str,
        table:       str,
        from_time:   Optional[datetime] = None,
        to_time:     Optional[datetime] = None,
    ) -> VerifyResult:
        t0 = time.monotonic()

        where = "database_id = :db AND schema_name = :s AND table_name = :t"
        params: dict = {"db": database_id, "s": schema, "t": table}
        if from_time:
            where += " AND event_time >= :from_time"
            params["from_time"] = from_time
        if to_time:
            where += " AND event_time < :to_time"
            params["to_time"] = to_time

        # Charger le hash initial depuis le dernier checkpoint avant from_time
        prev_hash = await self._get_initial_hash(database_id, schema, table, from_time)
        checked   = 0
        offset    = 0

        while True:
            rows = await self._session.execute(text(f"""
                SELECT id, event_time, operation, transaction_id, scn,
                       primary_key, before_data, after_data, db_username,
                       client_ip, event_hash, previous_event_hash
                FROM audit_event
                WHERE {where}
                ORDER BY event_time ASC, id ASC
                LIMIT {BATCH_SIZE} OFFSET :offset
            """), {**params, "offset": offset})

            batch = rows.fetchall()
            if not batch:
                break

            for row in batch:
                r = dict(row._mapping)
                stored_hash   = r.pop("event_hash", "")
                stored_prev   = r.pop("previous_event_hash", None)
                event_id_int  = r["id"]

                # Reconstruire l'objet minimal pour le canonical
                from engine.models import AuditEvent, RiskLevel
                import uuid as _uuid
                mock_event = AuditEvent(
                    event_id          = _uuid.uuid4(),
                    raw_event_id      = 0,
                    idempotency_key   = "",
                    source_adapter    = "",
                    source_position   = "",
                    database_id       = database_id,
                    database_name     = "",
                    schema_name       = schema,
                    table_name        = table,
                    operation         = r.get("operation", ""),
                    transaction_id    = r.get("transaction_id"),
                    scn               = r.get("scn"),
                    commit_scn        = None,
                    event_time        = r.get("event_time") or datetime.utcnow(),
                    commit_time       = None,
                    primary_key       = r.get("primary_key") or {},
                    before_data       = r.get("before_data") or {},
                    after_data        = r.get("after_data") or {},
                    changed_columns   = [],
                    db_user_id        = None,
                    db_username       = r.get("db_username"),
                    app_user          = None,
                    client_identifier = None,
                    application_id    = None,
                    application_name  = None,
                    client_ip         = r.get("client_ip"),
                    hostname          = None,
                    module            = None,
                    action            = None,
                    db_id             = event_id_int,
                )

                canonical      = _build_canonical(mock_event)
                expected_hash  = hashlib.sha256(
                    (canonical + prev_hash).encode("utf-8")
                ).hexdigest()

                if stored_hash != expected_hash:
                    duration_ms = int((time.monotonic() - t0) * 1000)
                    await self._update_checkpoint(database_id, schema, table, ok=False)
                    return VerifyResult(
                        ok=False, events_checked=checked,
                        error_at_id=event_id_int,
                        error_message=(
                            f"Hash mismatch at event {event_id_int}: "
                            f"expected={expected_hash[:16]}…, stored={stored_hash[:16]}…"
                        ),
                        duration_ms=duration_ms,
                    )

                prev_hash = stored_hash
                checked  += 1

            offset += BATCH_SIZE

        duration_ms = int((time.monotonic() - t0) * 1000)
        await self._update_checkpoint(database_id, schema, table, ok=True)
        logger.info({
            "component":      "integrity_verifier",
            "message":        "Verification OK",
            "table":          f"{schema}.{table}",
            "events_checked": checked,
            "duration_ms":    duration_ms,
        })
        return VerifyResult(
            ok=True, events_checked=checked,
            error_at_id=None, error_message=None,
            duration_ms=duration_ms,
        )

    async def _get_initial_hash(
        self, db_id: int, schema: str, table: str,
        from_time: Optional[datetime],
    ) -> str:
        if from_time is None:
            return GENESIS

        row = await self._session.execute(text("""
            SELECT last_event_hash FROM audit_integrity_checkpoint
            WHERE database_id = :db AND schema_name = :s AND table_name = :t
              AND checkpoint_time <= :ft
            ORDER BY checkpoint_time DESC LIMIT 1
        """), {"db": db_id, "s": schema, "t": table, "ft": from_time})
        r = row.fetchone()
        return r[0] if r and r[0] else GENESIS

    async def _update_checkpoint(
        self, db_id: int, schema: str, table: str, ok: bool
    ) -> None:
        await self._session.execute(text("""
            UPDATE audit_integrity_checkpoint
            SET verified_at = now(), verified_ok = :ok
            WHERE database_id = :db AND schema_name = :s AND table_name = :t
              AND checkpoint_time = (
                SELECT MAX(checkpoint_time) FROM audit_integrity_checkpoint
                WHERE database_id = :db AND schema_name = :s AND table_name = :t
              )
        """), {"ok": ok, "db": db_id, "s": schema, "t": table})
        await self._session.commit()
