"""
Checkpoint Manager — persistence double PostgreSQL + fichier local.

Garantit que la position CDC (SCN) est sauvegardée de manière durable.
En cas d'indisponibilité temporaire de PostgreSQL, le fichier local
permet la reprise depuis la dernière position confirmée.

Supporte deux variantes :
- save()          : checkpoint standard (SCN + timestamp)
- save_extended() : checkpoint étendu pour OLR (SCN + fichier + offset)
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, UTC
from pathlib  import Path
from typing   import Optional

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("audit.cdc.checkpoint")


class CheckpointManager:
    """
    Persistence double : PostgreSQL (principal) + fichier JSON local (secours).

    Le fichier local permet la reprise si PostgreSQL est temporairement
    indisponible au moment du redémarrage du service CDC.
    La position est toujours celle du dernier commit_scn confirmé —
    jamais le SCN reçu mais non encore traité.
    """

    def __init__(
        self,
        database_id:  int,
        adapter_type: str,
        db_session:   AsyncSession,
        local_path:   Path = Path("/var/lib/audit-appliance/checkpoints"),
    ) -> None:
        self._database_id  = database_id
        self._adapter_type = adapter_type
        self._session      = db_session
        self._local_file   = local_path / f"checkpoint_{database_id}_{adapter_type}.json"
        self._local_file.parent.mkdir(parents=True, exist_ok=True)

    # ── Sauvegarde standard ───────────────────────────────────────────────────

    async def save(
        self,
        scn:         int,
        commit_scn:  int,
        event_time:  datetime,
        lag_seconds: Optional[float] = None,
    ) -> None:
        """Persiste le checkpoint en PostgreSQL puis en fichier local."""
        data = {
            "last_scn":        scn,
            "last_commit_scn": commit_scn,
            "last_event_time": event_time.isoformat(),
            "lag_seconds":     lag_seconds,
            "updated_at":      datetime.now(UTC).isoformat(),
            "adapter_type":    self._adapter_type,
        }
        await self._save_to_postgres(scn, commit_scn, event_time, lag_seconds)
        self._save_to_file(data)

    # ── Sauvegarde étendue (OLR file mode) ────────────────────────────────────

    async def save_extended(
        self,
        scn:         int,
        commit_scn:  int,
        event_time:  datetime,
        extra:       Optional[dict] = None,
        lag_seconds: Optional[float] = None,
    ) -> None:
        """
        Variante de save() qui stocke des champs supplémentaires.
        Utilisée par OLRFileAdapter pour conserver filepath + offset.
        """
        data = {
            "last_scn":        scn,
            "last_commit_scn": commit_scn,
            "last_event_time": event_time.isoformat(),
            "lag_seconds":     lag_seconds,
            "updated_at":      datetime.now(UTC).isoformat(),
            "adapter_type":    self._adapter_type,
        }
        if extra:
            data.update(extra)

        await self._save_to_postgres(scn, commit_scn, event_time, lag_seconds)
        self._save_to_file(data)

    # ── Chargement ────────────────────────────────────────────────────────────

    async def load(self) -> Optional[dict]:
        """
        Charge le dernier checkpoint.
        Préfère PostgreSQL ; se rabat sur le fichier local si PostgreSQL
        est indisponible ou ne contient pas de checkpoint pour cette source.
        """
        # 1. Essayer PostgreSQL
        try:
            from sqlalchemy import text
            row = await self._session.execute(text("""
                SELECT last_scn, last_commit_scn, last_event_time,
                       lag_seconds, updated_at
                FROM cdc_checkpoint
                WHERE database_id = :db_id
                LIMIT 1
            """), {"db_id": self._database_id})
            r = row.fetchone()
            if r and r[0] is not None:
                return dict(r._mapping)
        except Exception as exc:
            logger.warning({
                "component": "checkpoint",
                "message":   f"PostgreSQL checkpoint load failed: {exc} — using local file",
            })

        # 2. Fallback : fichier local
        if self._local_file.exists():
            try:
                data = json.loads(self._local_file.read_text(encoding="utf-8"))
                logger.info({
                    "component": "checkpoint",
                    "message":   "Checkpoint loaded from local file",
                    "scn":       data.get("last_commit_scn"),
                    "file":      str(self._local_file),
                })
                return data
            except (json.JSONDecodeError, OSError) as exc:
                logger.error({
                    "component": "checkpoint",
                    "message":   f"Local checkpoint file corrupted: {exc}",
                })

        return None

    async def reset(self) -> None:
        """
        Réinitialise le checkpoint (reprise depuis le SCN courant).
        À utiliser uniquement si les REDO logs ont été purgés.
        """
        try:
            from sqlalchemy import text
            await self._session.execute(text("""
                UPDATE cdc_checkpoint
                SET last_scn = NULL, last_commit_scn = NULL,
                    last_event_time = NULL, status = 'STOPPED'
                WHERE database_id = :db_id
            """), {"db_id": self._database_id})
            await self._session.commit()
        except Exception:
            await self._session.rollback()

        if self._local_file.exists():
            self._local_file.unlink()

        logger.info({
            "component": "checkpoint",
            "message":   "Checkpoint reset — will start from current SCN",
            "database_id": self._database_id,
        })

    # ── Privé ─────────────────────────────────────────────────────────────────

    async def _save_to_postgres(
        self,
        scn:         int,
        commit_scn:  int,
        event_time:  datetime,
        lag_seconds: Optional[float],
    ) -> None:
        try:
            from sqlalchemy import text
            await self._session.execute(text("""
                INSERT INTO cdc_checkpoint
                    (database_id, adapter_type, last_scn, last_commit_scn,
                     last_event_time, lag_seconds, status, updated_at)
                VALUES
                    (:db_id, :adapter, :scn, :commit_scn,
                     :event_time, :lag, 'RUNNING', now())
                ON CONFLICT (database_id) DO UPDATE SET
                    last_scn        = EXCLUDED.last_scn,
                    last_commit_scn = EXCLUDED.last_commit_scn,
                    last_event_time = EXCLUDED.last_event_time,
                    lag_seconds     = EXCLUDED.lag_seconds,
                    status          = 'RUNNING',
                    updated_at      = now()
            """), {
                "db_id":      self._database_id,
                "adapter":    self._adapter_type,
                "scn":        scn,
                "commit_scn": commit_scn,
                "event_time": event_time,
                "lag":        lag_seconds,
            })
            await self._session.commit()
        except Exception as exc:
            await self._session.rollback()
            logger.warning({
                "component": "checkpoint",
                "message":   f"PostgreSQL checkpoint save failed: {exc}",
            })

    def _save_to_file(self, data: dict) -> None:
        """Écriture atomique via fichier temporaire."""
        try:
            tmp = self._local_file.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(data, default=str, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp.replace(self._local_file)
        except OSError as exc:
            logger.error({
                "component": "checkpoint",
                "message":   f"Local checkpoint write failed: {exc}",
            })
