"""
EnrichmentService — résolution des identités utilisateur et application.

Résout :
- db_user_id  : audit_db_user (upsert par username)
- application_id : audit_application (upsert par module/hostname)
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy        import text
from sqlalchemy.ext.asyncio import AsyncSession

from engine.models import AuditEvent

logger = logging.getLogger("audit.engine.enrichment")

# Cache mémoire pour éviter les aller-retours PostgreSQL répétitifs
_USER_CACHE: dict[tuple[int, str], int] = {}
_APP_CACHE:  dict[tuple[int, str], int] = {}
_CACHE_MAX = 20_000


class EnrichmentService:

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def enrich(self, event: AuditEvent) -> None:
        """Résout db_user_id et application_id en place."""
        if event.db_username:
            event.db_user_id = await self._resolve_user(
                event.database_id, event.db_username
            )

        if event.module or event.hostname:
            event.application_id = await self._resolve_application(
                event.database_id,
                event.module or event.hostname or "UNKNOWN",
            )

    async def _resolve_user(self, db_id: int, username: str) -> Optional[int]:
        cache_key = (db_id, username)
        if cache_key in _USER_CACHE:
            return _USER_CACHE[cache_key]

        result = await self._session.execute(text("""
            INSERT INTO audit_db_user (database_id, username, first_seen_at, last_seen_at)
            VALUES (:db, :u, now(), now())
            ON CONFLICT (database_id, username) DO UPDATE
                SET last_seen_at = now(),
                    event_count  = audit_db_user.event_count + 1
            RETURNING id
        """), {"db": db_id, "u": username})
        await self._session.commit()

        row = result.fetchone()
        if row:
            if len(_USER_CACHE) >= _CACHE_MAX:
                _USER_CACHE.clear()
            _USER_CACHE[cache_key] = row[0]
            return row[0]
        return None

    async def _resolve_application(self, db_id: int, module: str) -> Optional[int]:
        cache_key = (db_id, module)
        if cache_key in _APP_CACHE:
            return _APP_CACHE[cache_key]

        result = await self._session.execute(text("""
            INSERT INTO audit_application (database_id, display_name, first_seen_at)
            VALUES (:db, :name, now())
            ON CONFLICT (database_id, display_name) DO UPDATE
                SET display_name = EXCLUDED.display_name
            RETURNING id
        """), {"db": db_id, "name": module})
        await self._session.commit()

        row = result.fetchone()
        if row:
            if len(_APP_CACHE) >= _CACHE_MAX:
                _APP_CACHE.clear()
            _APP_CACHE[cache_key] = row[0]
            return row[0]
        return None
