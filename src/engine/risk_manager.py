"""
RiskRuleManager — rechargement à chaud des règles de risque.
Surveille la base toutes les N secondes et recharge si des règles ont changé.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, UTC

from sqlalchemy        import text
from sqlalchemy.ext.asyncio import AsyncSession

from engine.risk import RiskEngine

logger = logging.getLogger("audit.engine.risk_manager")


class RiskRuleManager:

    def __init__(
        self,
        engine:          RiskEngine,
        session:         AsyncSession,
        reload_interval: int = 60,
    ) -> None:
        self._engine   = engine
        self._session  = session
        self._interval = reload_interval
        self._last_reload: datetime = datetime.now(UTC)

    async def watch(self) -> None:
        """Boucle de rechargement périodique — tourne en parallèle du pipeline."""
        while True:
            await asyncio.sleep(self._interval)
            try:
                # Vérifier si une règle a été modifiée depuis le dernier rechargement
                row = await self._session.execute(text("""
                    SELECT MAX(created_at) FROM audit_rule WHERE is_active = TRUE
                """))
                latest = row.scalar()
                if latest and latest.replace(tzinfo=UTC) > self._last_reload:
                    await self._engine.load_rules()
                    self._last_reload = datetime.now(UTC)
                    logger.info({
                        "component": "risk_manager",
                        "message":   "Rules reloaded (change detected)",
                    })
            except Exception as exc:
                logger.warning({
                    "component": "risk_manager",
                    "message":   f"Rule reload check failed: {exc}",
                })
