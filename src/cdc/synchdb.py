"""
SynchDB CDC Adapter — polling HTTP vers l'API SynchDB.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime  import datetime, UTC
from typing    import AsyncIterator, Optional

import httpx

from cdc.adapter    import CDCAdapter, AdapterHealth, AdapterStatus
from cdc.checkpoint import CheckpointManager
from cdc.exceptions import CDCConnectionError, CDCPositionError
from cdc.models     import CDCEvent, ColumnValue, DMLOperation, ValueSource

logger = logging.getLogger("audit.cdc.synchdb")

RETRY_DELAYS = [2, 5, 10, 30, 60]
OP_MAP = {
    "INSERT": DMLOperation.INSERT,
    "UPDATE": DMLOperation.UPDATE,
    "DELETE": DMLOperation.DELETE,
    "TRUNCATE": DMLOperation.TRUNCATE,
    "DDL": DMLOperation.DDL,
}


class SynchDBAdapter(CDCAdapter):

    def __init__(
        self,
        base_url:           str,
        database_id:        int,
        database_name:      str,
        checkpoint_manager: CheckpointManager,
        poll_interval_ms:   int = 500,
        batch_size:         int = 100,
        tables_filter:      Optional[list[str]] = None,
        api_key:            str = "",
    ) -> None:
        self._url         = base_url.rstrip("/")
        self._db_id       = database_id
        self._db_name     = database_name
        self._checkpoint  = checkpoint_manager
        self._poll_ms     = poll_interval_ms
        self._batch       = batch_size
        self._filter      = set(tables_filter or [])
        self._api_key     = api_key

        self._status      = AdapterStatus.STOPPED
        self._last_scn:   Optional[int] = None
        self._events_rx   = 0
        self._events_ok   = 0
        self._errors      = 0
        self._error_msg:  Optional[str] = None
        self._start_time  = 0.0
        self._paused      = False

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["X-API-Key"] = api_key
        self._client = httpx.AsyncClient(
            base_url=self._url, headers=headers, timeout=30.0
        )

    async def connect(self) -> None:
        self._start_time = time.monotonic()
        self._status     = AdapterStatus.CONNECTING

        try:
            resp = await self._client.get("/health")
            resp.raise_for_status()
        except Exception as exc:
            raise CDCConnectionError(f"SynchDB unreachable at {self._url}: {exc}")

        cp = await self._checkpoint.load()
        if cp:
            self._last_scn = cp.get("last_commit_scn")

        self._status = AdapterStatus.RUNNING
        logger.info({
            "component":  "cdc.synchdb",
            "message":    "Connected to SynchDB",
            "url":        self._url,
            "resume_scn": self._last_scn,
        })
        await self.on_connect()

    async def events(self) -> AsyncIterator[Optional[CDCEvent]]:
        import asyncio
        retry_idx = 0

        while True:
            if self._paused:
                await asyncio.sleep(1)
                continue

            try:
                params = {"limit": self._batch}
                if self._last_scn:
                    params["after_scn"] = self._last_scn

                resp = await self._client.get("/changes", params=params)
                resp.raise_for_status()
                data   = resp.json()
                changes = data.get("changes", [])
                retry_idx = 0

                for raw in changes:
                    self._events_rx += 1
                    event = self._parse(raw)
                    if event:
                        yield event
                    else:
                        yield None

                if not changes:
                    await asyncio.sleep(self._poll_ms / 1000)
                    yield None  # heartbeat

            except CDCPositionError as exc:
                logger.error({
                    "component": "cdc.synchdb",
                    "message":   f"SCN too old: {exc} — reset checkpoint",
                })
                self._last_scn = None
                self._errors  += 1
            except Exception as exc:
                delay = RETRY_DELAYS[min(retry_idx, len(RETRY_DELAYS) - 1)]
                self._errors  += 1
                self._error_msg = str(exc)
                self._status    = AdapterStatus.ERROR
                logger.warning({
                    "component": "cdc.synchdb",
                    "message":   f"Poll error: {exc} — retry in {delay}s",
                })
                await asyncio.sleep(delay)
                retry_idx += 1
                self._status = AdapterStatus.RUNNING

    def _parse(self, raw: dict) -> Optional[CDCEvent]:
        try:
            op_str = str(raw.get("operation", "")).upper()
            op     = OP_MAP.get(op_str)
            if not op:
                return None

            schema = str(raw.get("schema", ""))
            table  = str(raw.get("table",  ""))

            # Filtre par table
            if self._filter:
                full = f"{schema}.{table}"
                if full not in self._filter and f"{schema}.%" not in self._filter:
                    return None

            before_raw = raw.get("before") or {}
            after_raw  = raw.get("after")  or {}

            before = {
                k: ColumnValue(value=v, source=ValueSource.CAPTURED)
                for k, v in before_raw.items()
            }
            after = {
                k: ColumnValue(value=v, source=ValueSource.CAPTURED)
                for k, v in after_raw.items()
            }

            ts_str = raw.get("event_time") or raw.get("commit_time")
            if ts_str:
                from datetime import timezone
                try:
                    ts = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                except ValueError:
                    ts = datetime.now(UTC)
            else:
                ts = datetime.now(UTC)

            return CDCEvent(
                event_id         = str(raw.get("event_id") or uuid.uuid4()),
                source_adapter   = "synchdb",
                source_position  = str(raw.get("commit_scn") or raw.get("scn") or 0),
                database         = str(raw.get("database", self._db_name)),
                schema           = schema,
                table            = table,
                operation        = op,
                transaction_id   = raw.get("transaction_id"),
                scn              = raw.get("scn"),
                commit_scn       = raw.get("commit_scn"),
                event_time       = ts,
                commit_time      = ts,
                primary_key      = raw.get("primary_key") or {},
                before           = before,
                after            = after,
                db_user          = raw.get("db_user"),
                client_identifier = raw.get("client_identifier"),
                module           = raw.get("module"),
                action           = raw.get("action"),
                client_ip        = raw.get("client_ip"),
                hostname         = raw.get("hostname"),
            )
        except Exception as exc:
            self._errors += 1
            logger.warning({"component": "cdc.synchdb", "message": f"Parse error: {exc}"})
            return None

    async def commit(self, position: str) -> None:
        scn = int(position)
        self._last_scn    = scn
        self._events_ok  += 1
        await self._checkpoint.save(scn=scn, commit_scn=scn, event_time=datetime.now(UTC))

    async def status(self) -> AdapterHealth:
        return AdapterHealth(
            status=self._status, last_scn=self._last_scn, last_event_time=None,
            lag_seconds=None, events_received=self._events_rx,
            events_committed=self._events_ok, errors=self._errors,
            error_message=self._error_msg, adapter_type="synchdb",
            database_name=self._db_name,
            uptime_seconds=time.monotonic() - self._start_time,
        )

    async def pause(self)  -> None:
        self._paused = True;  self._status = AdapterStatus.PAUSED
    async def resume(self) -> None:
        self._paused = False; self._status = AdapterStatus.RUNNING
    async def close(self)  -> None:
        self._status = AdapterStatus.STOPPED
        await self._client.aclose()
