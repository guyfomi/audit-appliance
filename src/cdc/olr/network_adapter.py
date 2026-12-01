"""
OLR Network Adapter — reçoit les événements OLR via socket TCP.

OpenLogReplicator envoie les messages JSON sur un socket TCP (target type=NETWORK).
Ce module écoute sur le port configuré, parse les messages et les convertit en CDCEvent.

Protocole OLR Network :
  - OLR se connecte en tant que CLIENT vers l'adresse/port configurée
  - Chaque message est délimité par un newline (\n)
  - Format : JSON brut (un objet par ligne)
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, UTC
from typing   import AsyncIterator, Optional

from cdc.adapter    import CDCAdapter, AdapterHealth, AdapterStatus
from cdc.checkpoint import CheckpointManager
from cdc.models     import CDCEvent, ColumnValue, DMLOperation, ValueSource
from cdc.exceptions import CDCConnectionError, CDCPositionError
from .models        import parse_olr_message, OLRMessage

logger = logging.getLogger("audit.cdc.olr.network")

RETRY_DELAYS = [2, 5, 10, 30, 60]


class OLRNetworkAdapter(CDCAdapter):
    """
    CDCAdapter pour OpenLogReplicator en mode NETWORK (socket TCP).

    OLR se connecte à l'adresse/port configurée et envoie les messages JSON.
    Ce module agit comme serveur TCP : il attend la connexion d'OLR.

    Configuration OLR (OpenLogReplicator.json) :
        "targets": [{
            "type": "NETWORK",
            "host": "127.0.0.1",
            "port": 9000
        }]
    """

    def __init__(
        self,
        host:               str,
        port:               int,
        database_name:      str,
        checkpoint_manager: CheckpointManager,
        reconnect_delay_s:  int = 5,
    ) -> None:
        self._host        = host
        self._port        = port
        self._db_name     = database_name
        self._checkpoint  = checkpoint_manager
        self._reconnect_s = reconnect_delay_s

        self._server:     Optional[asyncio.Server] = None
        self._reader:     Optional[asyncio.StreamReader] = None
        self._writer:     Optional[asyncio.StreamWriter] = None
        self._status      = AdapterStatus.STOPPED
        self._last_scn:   Optional[int] = None
        self._events_rx   = 0
        self._events_ok   = 0
        self._errors      = 0
        self._error_msg:  Optional[str] = None
        self._start_time  = 0.0
        self._paused      = False
        self._conn_event  = asyncio.Event()

    async def connect(self) -> None:
        import time
        self._start_time = time.monotonic()
        self._status     = AdapterStatus.CONNECTING

        # Charger le dernier checkpoint
        cp = await self._checkpoint.load()
        self._last_scn = cp["last_commit_scn"] if cp else None

        # Démarrer le serveur TCP — OLR se connectera à nous
        self._server = await asyncio.start_server(
            self._handle_olr_connection,
            host=self._host,
            port=self._port,
        )
        logger.info({
            "component": "cdc.olr.network",
            "message":   f"TCP server listening on {self._host}:{self._port}",
            "database":  self._db_name,
            "resume_scn": self._last_scn,
        })
        self._status = AdapterStatus.CONNECTING  # En attente de la connexion OLR
        await self.on_connect()

    async def _handle_olr_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        logger.info({
            "component": "cdc.olr.network",
            "message":   f"OLR connected from {peer}",
        })
        self._reader = reader
        self._writer = writer
        self._status = AdapterStatus.RUNNING
        self._conn_event.set()
        await self.on_reconnect()

    async def events(self) -> AsyncIterator[CDCEvent]:
        # Attendre la connexion initiale d'OLR (max 120s)
        try:
            await asyncio.wait_for(self._conn_event.wait(), timeout=120)
        except asyncio.TimeoutError:
            self._status    = AdapterStatus.ERROR
            self._error_msg = "OLR did not connect within 120s"
            raise CDCConnectionError(self._error_msg)

        buffer = b""
        retry_idx = 0

        while True:
            if self._paused:
                await asyncio.sleep(1)
                continue

            if self._reader is None or self._reader.at_eof():
                # Connexion perdue — attendre reconnexion OLR
                self._status = AdapterStatus.ERROR
                delay = RETRY_DELAYS[min(retry_idx, len(RETRY_DELAYS) - 1)]
                logger.warning({
                    "component": "cdc.olr.network",
                    "message":   f"OLR disconnected, waiting {delay}s for reconnect",
                })
                self._conn_event.clear()
                self._reader = None
                self._writer = None
                try:
                    await asyncio.wait_for(self._conn_event.wait(), timeout=300)
                    retry_idx = 0
                    continue
                except asyncio.TimeoutError:
                    retry_idx += 1
                    continue

            try:
                chunk = await asyncio.wait_for(
                    self._reader.read(65536),
                    timeout=5.0,
                )
                if not chunk:
                    self._reader = None
                    continue

                buffer += chunk
                # OLR délimite les messages par \n
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue

                    self._events_rx += 1
                    event = self._parse_line(line)
                    if event:
                        yield event

            except asyncio.TimeoutError:
                yield None  # heartbeat — pas de données pendant 5s
            except Exception as exc:
                self._errors += 1
                self._error_msg = str(exc)
                logger.error({
                    "component": "cdc.olr.network",
                    "message":   f"Read error: {exc}",
                })
                self._reader = None

    def _parse_line(self, line: bytes) -> Optional[CDCEvent]:
        """Parse une ligne JSON OLR en CDCEvent."""
        try:
            raw = json.loads(line.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            self._errors += 1
            logger.warning({
                "component": "cdc.olr.network",
                "message":   f"JSON parse error: {exc}",
                "line_preview": line[:200].decode("utf-8", errors="replace"),
            })
            return None

        msg = parse_olr_message(raw, self._db_name)
        if msg is None:
            return None

        return _olr_message_to_cdc_event(msg)

    async def commit(self, position: str) -> None:
        scn = int(position)
        self._last_scn = scn
        self._events_ok += 1
        await self._checkpoint.save(
            scn=scn, commit_scn=scn, event_time=datetime.now(UTC)
        )

    async def status(self) -> AdapterHealth:
        import time
        return AdapterHealth(
            status=self._status,
            last_scn=self._last_scn,
            last_event_time=None,
            lag_seconds=None,
            events_received=self._events_rx,
            events_committed=self._events_ok,
            errors=self._errors,
            error_message=self._error_msg,
            adapter_type="openlogreplicator-network",
            database_name=self._db_name,
            uptime_seconds=time.monotonic() - self._start_time,
        )

    async def pause(self) -> None:
        self._paused = True
        self._status = AdapterStatus.PAUSED

    async def resume(self) -> None:
        self._paused = False
        self._status = AdapterStatus.RUNNING

    async def close(self) -> None:
        self._status = AdapterStatus.STOPPED
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        logger.info({"component": "cdc.olr.network", "message": "TCP server closed"})
