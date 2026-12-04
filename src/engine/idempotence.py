"""
IdempotenceService — déduplication des événements CDC.

Utilise la clé d'idempotence SHA-256 calculée dans CDCEvent
pour détecter et rejeter les doublons. Garantit que chaque
événement Oracle n'est traité qu'une seule fois même en cas
de replay du CDC.
"""
from __future__ import annotations

import logging
from sqlalchemy        import text
from sqlalchemy.ext.asyncio import AsyncSession
from cdc.models import CDCEvent

logger = logging.getLogger("audit.engine.idempotence")


class IdempotenceService:

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        # Cache mémoire pour les vérifications fréquentes dans la même session
        self._seen: set[str] = set()
        self._cache_max = 50_000

    async def check_and_mark(self, event: CDCEvent) -> bool:
        """
        Vérifie si l'événement est un doublon et l'enregistre si nouveau.

        Retourne True si doublon (à ignorer), False si nouveau (à traiter).

        Stratégie double :
        1. Cache mémoire local (ultra-rapide, session en cours)
        2. Table PostgreSQL audit_idempotency_key (persistant entre redémarrages)
        """
        key = event.idempotency_key

        # 1. Cache mémoire
        if key in self._seen:
            logger.debug({
                "component": "idempotence",
                "message":   "Duplicate (memory cache)",
                "key":       key[:16],
            })
            return True

        # 2. Base de données — INSERT ... ON CONFLICT
        result = await self._session.execute(text("""
            INSERT INTO audit_idempotency_key
                (idempotency_key, source_adapter, database_name,
                 schema_name, table_name, operation, scn, received_at)
            VALUES
                (:key, :adapter, :db, :schema, :table, :op, :scn, now())
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING idempotency_key
        """), {
            "key":     key,
            "adapter": event.source_adapter,
            "db":      event.database,
            "schema":  event.schema,
            "table":   event.table,
            "op":      event.operation.value,
            "scn":     event.scn,
        })
        await self._session.commit()

        inserted = result.fetchone() is not None

        if not inserted:
            # La clé existait déjà → doublon
            logger.info({
                "component": "idempotence",
                "message":   "Duplicate detected (PostgreSQL)",
                "key":       key[:16],
                "table":     f"{event.schema}.{event.table}",
                "scn":       event.scn,
            })
            return True

        # Nouveau — ajouter au cache mémoire
        if len(self._seen) >= self._cache_max:
            # Vider le cache si trop grand (évite les fuites mémoire)
            self._seen.clear()
        self._seen.add(key)
        return False
