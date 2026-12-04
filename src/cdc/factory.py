"""
CDC Adapter Factory — point d'entrée unique pour instancier n'importe quel adapter.

Ajouter un nouveau CDC = ajouter un elif ici + implémenter CDCAdapter.
Le moteur d'audit ne connaît jamais les classes concrètes directement.

Adaptateurs disponibles :
  - synchdb           : SynchDB via API HTTP (défaut v1)
  - openlogreplicator : OpenLogReplicator en mode network (socket TCP)
  - openlogreplicator-file : OpenLogReplicator en mode file (répertoire JSON)
  - mock              : Générateur synthétique pour tests

Configuration via appliance.env :
  CDC_ADAPTER=openlogreplicator
  OLR_MODE=network   (ou file)
  OLR_HOST=127.0.0.1
  OLR_PORT=9000
  OLR_OUTPUT_DIR=/var/olr/output
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing  import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from cdc.adapter    import CDCAdapter
from cdc.checkpoint import CheckpointManager

logger = logging.getLogger("audit.cdc.factory")


def create_adapter(
    adapter_type: str,
    config:       dict,
    database_id:  int,
    db_session:   AsyncSession,
) -> CDCAdapter:
    """
    Instancie le bon CDCAdapter selon le type demandé.

    Paramètres config reconnus selon l'adapter :

    SynchDB :
        synchdb_url, synchdb_api_key, database_name,
        poll_interval_ms, batch_size, tables_filter

    OpenLogReplicator (network) :
        olr_host, olr_port, database_name, reconnect_delay_s

    OpenLogReplicator (file) :
        olr_output_dir, database_name, poll_interval_ms, file_pattern

    Mock :
        database_name, events_per_second, tables
    """
    adapter_type = adapter_type.lower().strip()

    cp = CheckpointManager(
        database_id=database_id,
        adapter_type=adapter_type,
        db_session=db_session,
    )

    logger.info({
        "component":    "factory",
        "message":      f"Creating CDC adapter: {adapter_type}",
        "database_id":  database_id,
    })

    # ── SynchDB ───────────────────────────────────────────────────────────────
    if adapter_type == "synchdb":
        from cdc.synchdb import SynchDBAdapter
        return SynchDBAdapter(
            base_url           = config["synchdb_url"],
            database_id        = database_id,
            database_name      = config.get("database_name", "ORACLE"),
            checkpoint_manager = cp,
            poll_interval_ms   = int(config.get("poll_interval_ms", 500)),
            batch_size         = int(config.get("batch_size", 100)),
            tables_filter      = _parse_tables_filter(config.get("tables_filter")),
            api_key            = config.get("synchdb_api_key", ""),
        )

    # ── OpenLogReplicator — mode réseau (socket TCP) ──────────────────────────
    if adapter_type in ("openlogreplicator", "olr", "openlogreplicator-network"):
        from cdc.olr.network_adapter import OLRNetworkAdapter
        host = config.get("olr_host", "127.0.0.1")
        port = int(config.get("olr_port", 9000))
        logger.info({
            "component": "factory",
            "message":   f"OLR Network mode — listening on {host}:{port}",
        })
        return OLRNetworkAdapter(
            host               = host,
            port               = port,
            database_name      = config.get("database_name", "ORACLE"),
            checkpoint_manager = cp,
            reconnect_delay_s  = int(config.get("olr_reconnect_delay_s", 5)),
        )

    # ── OpenLogReplicator — mode fichier ──────────────────────────────────────
    if adapter_type in ("openlogreplicator-file", "olr-file"):
        from cdc.olr.file_adapter import OLRFileAdapter
        output_dir = config.get("olr_output_dir", "/var/olr/output")
        logger.info({
            "component": "factory",
            "message":   f"OLR File mode — watching {output_dir}",
        })
        return OLRFileAdapter(
            output_dir         = output_dir,
            database_name      = config.get("database_name", "ORACLE"),
            checkpoint_manager = cp,
            poll_interval_ms   = int(config.get("poll_interval_ms", 200)),
            file_pattern       = config.get("file_pattern", "*.json"),
        )

    # ── Mock (tests et développement) ────────────────────────────────────────
    if adapter_type == "mock":
        from cdc.mock_adapter import MockAdapter
        return MockAdapter(
            database_name      = config.get("database_name", "TESTDB"),
            checkpoint_manager = cp,
            events_per_second  = float(config.get("events_per_second", 10)),
            tables             = _parse_tables_filter(config.get("tables_filter"))
                                 or ["BANK.CUSTOMER", "BANK.ACCOUNT"],
        )

    raise ValueError(
        f"Unknown CDC adapter type: '{adapter_type}'. "
        f"Supported: synchdb, openlogreplicator, openlogreplicator-file, mock"
    )


def _parse_tables_filter(value: Optional[str]) -> Optional[list[str]]:
    """Parse 'BANK.CUSTOMER,BANK.ACCOUNT' → ['BANK.CUSTOMER', 'BANK.ACCOUNT']."""
    if not value:
        return None
    tables = [t.strip() for t in str(value).split(",") if t.strip()]
    return tables if tables else None
