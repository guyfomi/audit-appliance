"""AuditEngine — Orchestrateur principal du moteur d'audit."""

class AuditEngine:
    def __init__(self, adapter, ingestion, idempotence, enrichment, risk, integrity, persistence, alerting):
        self.adapter = adapter
        self.ingestion = ingestion
        self.idempotence = idempotence
        self.enrichment = enrichment
        self.risk = risk
        self.integrity = integrity
        self.persistence = persistence
        self.alerting = alerting

    def start(self):
        pass

    def stop(self):
        pass

"""
Audit Engine — orchestrateur du pipeline de traitement CDC.

Pipeline séquentiel pour chaque CDCEvent :
  1. IngestionService     → audit_raw_event (écriture immédiate)
  2. IdempotenceService   → déduplication SHA-256
  3. NormalizationService → CDCEvent → AuditEvent + masquage
  4. EnrichmentService    → résolution user/application
  5. RiskEngine           → score 0–100 + risk_level
  6. IntegrityEngine      → chaîne SHA-256
  7. PersistenceService   → PostgreSQL atomique
  8. AlertingService      → non-bloquant (asyncio.create_task)
  9. adapter.commit(scn)  → checkpoint persiste
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from cdc.adapter  import CDCAdapter
from cdc.models   import CDCEvent
from engine.ingestion     import IngestionService
from engine.idempotence   import IdempotenceService
from engine.normalization import NormalizationService
from engine.enrichment    import EnrichmentService
from engine.risk          import RiskEngine
from engine.integrity     import IntegrityEngine
from engine.persistence   import PersistenceService
from engine.alerting      import AlertingService
from monitoring.metrics   import (
    events_processed, events_duplicated, events_failed,
    pipeline_duration,
)

logger = logging.getLogger("audit.engine")


class AuditEngine:

    def __init__(
        self,
        adapter:       CDCAdapter,
        ingestion:     IngestionService,
        idempotence:   IdempotenceService,
        normalization: NormalizationService,
        enrichment:    EnrichmentService,
        risk:          RiskEngine,
        integrity:     IntegrityEngine,
        persistence:   PersistenceService,
        alerting:      AlertingService,
    ) -> None:
        self._adapter       = adapter
        self._ingestion     = ingestion
        self._idempotence   = idempotence
        self._normalization = normalization
        self._enrichment    = enrichment
        self._risk          = risk
        self._integrity     = integrity
        self._persistence   = persistence
        self._alerting      = alerting
        self._running       = True
        self._processed     = 0
        self._duplicates    = 0
        self._failures      = 0

    async def run(self) -> None:
        await self._adapter.connect()
        logger.info({"component": "engine", "message": "Pipeline running"})

        async for event in self._adapter.events():
            if not self._running:
                break
            if event is None:
                continue   # heartbeat
            await self._process(event)

        await self._adapter.close()
        logger.info({
            "component":  "engine",
            "message":    "Pipeline stopped",
            "processed":  self._processed,
            "duplicates": self._duplicates,
            "failures":   self._failures,
        })

    async def _process(self, event: CDCEvent) -> None:
        import time
        t0 = time.monotonic()

        try:
            # ── Étape 1 : Ingestion brute ─────────────────────────────────────
            raw_id = await self._ingestion.ingest(event)

            # ── Étape 2 : Idempotence ─────────────────────────────────────────
            is_duplicate = await self._idempotence.check_and_mark(event)
            if is_duplicate:
                self._duplicates += 1
                events_duplicated.inc()
                await self._adapter.commit(event.source_position)
                return

            # ── Étape 3 : Normalisation + masquage ───────────────────────────
            audit_event = await self._normalization.normalize(event, raw_id)
            if audit_event is None:
                await self._adapter.commit(event.source_position)
                return

            # ── Étape 4 : Enrichissement ──────────────────────────────────────
            await self._enrichment.enrich(audit_event)

            # ── Étape 5 : Risk scoring ────────────────────────────────────────
            await self._risk.evaluate(audit_event)

            # ── Étape 6 : Intégrité SHA-256 ───────────────────────────────────
            await self._integrity.compute_hash(audit_event)

            # ── Étape 7 : Persistence PostgreSQL ─────────────────────────────
            await self._persistence.persist(audit_event)

            # ── Étape 8 : Alertes (non-bloquant) ─────────────────────────────
            asyncio.create_task(self._alerting.dispatch(audit_event))

            # ── Étape 9 : Commit du checkpoint ───────────────────────────────
            await self._adapter.commit(event.source_position)

            self._processed += 1
            events_processed.labels(
                operation=audit_event.operation,
                risk_level=audit_event.risk_level.value,
            ).inc()
            pipeline_duration.observe(time.monotonic() - t0)

        except Exception as exc:
            self._failures += 1
            events_failed.inc()
            logger.error({
                "component": "engine",
                "message":   f"Event processing failed: {exc}",
                "event_id":  event.event_id,
                "table":     f"{event.schema}.{event.table}",
                "scn":       event.scn,
            })
            # Ne pas commit le SCN → l'événement sera rejoué au redémarrage
            try:
                await self._ingestion.mark_failed(event, str(exc))
            except Exception:
                pass

    async def stop(self) -> None:
        self._running = False
        await self._adapter.pause()
        logger.info({"component": "engine", "message": "Stop requested"})
