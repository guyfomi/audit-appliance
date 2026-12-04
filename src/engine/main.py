"""
Oracle Data Audit & Forensics Appliance
Audit Engine — point d'entrée principal (version mise à jour)
Supporte : SynchDB, OpenLogReplicator (network + file), Mock

Ce fichier remplace src/engine/main.py.
Renommer : mv src/engine/main_updated.py src/engine/main.py
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys

from config.settings     import settings
from config.logging_cfg  import setup_logging
from db.session          import init_db, AsyncSessionLocal
from cdc.factory         import create_adapter
from engine.engine       import AuditEngine
from engine.ingestion    import IngestionService
from engine.idempotence  import IdempotenceService
from engine.normalization import NormalizationService
from engine.enrichment   import EnrichmentService
from engine.risk         import RiskEngine
from engine.risk_manager import RiskRuleManager
from engine.integrity    import IntegrityEngine
from engine.persistence  import PersistenceService
from engine.alerting     import AlertingService
#from engine.archive.partition_manager import PartitionManager

logger = logging.getLogger("audit.engine.main")


def _build_cdc_config() -> dict:
    """
    Construit le dictionnaire de configuration CDC depuis les settings.
    Supporte SynchDB, OpenLogReplicator (network/file) et Mock.
    """
    adapter = settings.cdc_adapter.lower()

    base = {
        "database_name": settings.oracle_service,
    }

    if adapter == "synchdb":
        return {
            **base,
            "synchdb_url":      settings.synchdb_url,
            "synchdb_api_key":  settings.synchdb_api_key,
            "poll_interval_ms": settings.cdc_poll_interval_ms,
            "batch_size":       settings.cdc_batch_size,
            "tables_filter":    settings.cdc_tables_filter,
        }

    if adapter in ("openlogreplicator", "olr", "openlogreplicator-network"):
        olr_mode = getattr(settings, "olr_mode", "network").lower()
        if olr_mode == "file":
            return {
                **base,
                "olr_output_dir":       getattr(settings, "olr_output_dir",   "/var/olr/output"),
                "poll_interval_ms":     getattr(settings, "olr_poll_interval_ms", 200),
                "file_pattern":         "*.json",
            }
        return {
            **base,
            "olr_host":             getattr(settings, "olr_host", "127.0.0.1"),
            "olr_port":             int(getattr(settings, "olr_port", 9000)),
            "olr_reconnect_delay_s": int(getattr(settings, "olr_reconnect_delay_s", 5)),
        }

    if adapter == "openlogreplicator-file":
        return {
            **base,
            "olr_output_dir":   getattr(settings, "olr_output_dir", "/var/olr/output"),
            "poll_interval_ms": getattr(settings, "olr_poll_interval_ms", 200),
        }

    if adapter == "mock":
        return {
            **base,
            "events_per_second": float(getattr(settings, "mock_eps", 10)),
            "tables_filter":     settings.cdc_tables_filter,
        }

    return base


async def main() -> None:
    setup_logging(settings.log_level)
    logger.info({
        "component":    "engine",
        "message":      "Audit Engine starting",
        "version":      settings.appliance_version,
        "cdc_adapter":  settings.cdc_adapter,
    })

    await init_db()

    async with AsyncSessionLocal() as session:
        # Partitions
       # pm      = PartitionManager(session)
       # created = await pm.ensure_partitions(months_ahead=2)
       # if created:
       #     logger.info({"component": "partitions", "message": f"Created: {created}"})

        # Services
        ingestion     = IngestionService(session)
        idempotence   = IdempotenceService(session)
        normalization = NormalizationService(session)
        enrichment    = EnrichmentService(session)
        risk          = RiskEngine(session)
        integrity     = IntegrityEngine(
            session, checkpoint_every_n=settings.integrity_checkpoint_every_n
        )
        persistence   = PersistenceService(session)
        alerting      = AlertingService(session)

        # Canaux d'alerte
        if settings.alert_email_enabled and settings.smtp_host:
            from engine.alerting_channels import EmailChannel
            alerting.register_channel(EmailChannel(settings))
        if settings.alert_webhook_enabled and getattr(settings, "alert_webhook_url", ""):
            from engine.alerting_channels import WebhookChannel
            alerting.register_channel(WebhookChannel(settings.alert_webhook_url))

        await risk.load_rules()

        # Adapter CDC — déterminé par CDC_ADAPTER dans appliance.env
        cdc_config = _build_cdc_config()
        logger.info({
            "component":  "engine",
            "message":    f"CDC adapter: {settings.cdc_adapter}",
            "config_keys": list(cdc_config.keys()),
        })

        adapter = create_adapter(
            adapter_type = settings.cdc_adapter,
            config       = cdc_config,
            database_id  = 1,
            db_session   = session,
        )

        engine = AuditEngine(
            adapter=adapter,
            ingestion=ingestion,
            idempotence=idempotence,
            normalization=normalization,
            enrichment=enrichment,
            risk=risk,
            integrity=integrity,
            persistence=persistence,
            alerting=alerting,
        )

        rule_manager = RiskRuleManager(
            engine=risk, session=session,
            reload_interval=settings.rule_reload_interval_seconds,
        )

        # Arrêt propre
        loop = asyncio.get_event_loop()

        def handle_shutdown(sig: signal.Signals) -> None:
            logger.info({"component": "engine", "message": f"Signal {sig.name} — stopping"})
            asyncio.create_task(engine.stop())

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda s=sig: handle_shutdown(s))

        logger.info({"component": "engine", "message": "Pipeline started"})
        await asyncio.gather(engine.run(), rule_manager.watch(), return_exceptions=True)

    logger.info({"component": "engine", "message": "Audit Engine stopped"})


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
