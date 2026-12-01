"""
Mock CDC Adapter — génère des événements synthétiques pour les tests.
Ne nécessite ni Oracle ni SynchDB ni OpenLogReplicator.
"""
from __future__ import annotations

import asyncio
import random
import time
import uuid
from datetime import datetime, UTC
from typing   import AsyncIterator, Optional

from cdc.adapter    import CDCAdapter, AdapterHealth, AdapterStatus
from cdc.checkpoint import CheckpointManager
from cdc.models     import CDCEvent, ColumnValue, DMLOperation, ValueSource

_OPERATIONS = [
    DMLOperation.INSERT,
    DMLOperation.UPDATE, DMLOperation.UPDATE, DMLOperation.UPDATE,
    DMLOperation.DELETE,
]
_DB_USERS = ["APPUSER", "BATCHJOB", "ADMIN01", "REPORTING"]
_IPS      = ["10.10.20.15", "10.10.20.16", "10.10.1.5", "10.10.10.2"]
_MODULES  = ["CORE_BANKING", "BATCH", "ADMIN", "REPORTING"]


class MockAdapter(CDCAdapter):
    """Génère des événements CDC synthétiques au débit demandé."""

    def __init__(
        self,
        database_name:      str,
        checkpoint_manager: CheckpointManager,
        events_per_second:  float = 10.0,
        tables:             Optional[list[str]] = None,
    ) -> None:
        self._db_name     = database_name
        self._checkpoint  = checkpoint_manager
        self._eps         = events_per_second
        self._tables      = tables or ["BANK.CUSTOMER", "BANK.ACCOUNT", "BANK.LOAN"]
        self._status      = AdapterStatus.STOPPED
        self._scn         = 100_000_000
        self._events_rx   = 0
        self._events_ok   = 0
        self._start_time  = 0.0
        self._paused      = False

    async def connect(self) -> None:
        self._start_time = time.monotonic()
        cp = await self._checkpoint.load()
        if cp and cp.get("last_commit_scn"):
            self._scn = int(cp["last_commit_scn"]) + 1
        self._status = AdapterStatus.RUNNING
        await self.on_connect()

    async def events(self) -> AsyncIterator[CDCEvent]:
        interval = 1.0 / self._eps
        while True:
            if self._paused:
                await asyncio.sleep(1)
                continue
            await asyncio.sleep(interval)
            self._events_rx += 1
            yield self._make_event()

    def _make_event(self) -> CDCEvent:
        self._scn += random.randint(1, 10)
        table_full = random.choice(self._tables)
        parts      = table_full.split(".", 1)
        schema     = parts[0] if len(parts) == 2 else "SCHEMA"
        table      = parts[1] if len(parts) == 2 else parts[0]
        operation  = random.choice(_OPERATIONS)
        pk_val     = str(random.randint(1, 9_999_999))

        before: dict[str, ColumnValue] = {}
        after:  dict[str, ColumnValue] = {}

        if operation != DMLOperation.INSERT:
            before = {
                "STATUS":       ColumnValue(random.choice(["ACTIVE", "BLOCKED"])),
                "CREDIT_LIMIT": ColumnValue(random.randint(100_000, 5_000_000)),
            }
        if operation != DMLOperation.DELETE:
            after = {
                "STATUS":       ColumnValue(random.choice(["ACTIVE", "BLOCKED"])),
                "CREDIT_LIMIT": ColumnValue(random.randint(100_000, 8_000_000)),
            }

        return CDCEvent(
            event_id         = str(uuid.uuid4()),
            source_adapter   = "mock",
            source_position  = str(self._scn),
            database         = self._db_name,
            schema           = schema,
            table            = table,
            operation        = operation,
            transaction_id   = f"{random.randint(1,20)}.{random.randint(1,99)}.{random.randint(100000,999999)}",
            scn              = self._scn,
            commit_scn       = self._scn + random.randint(1, 5),
            event_time       = datetime.now(UTC),
            commit_time      = datetime.now(UTC),
            primary_key      = {f"{table}_ID": pk_val},
            before           = before,
            after            = after,
            db_user          = random.choice(_DB_USERS),
            client_identifier = f"USER{random.randint(100, 999)}",
            module           = random.choice(_MODULES),
            action           = f"{table}_UPDATE",
            client_ip        = random.choice(_IPS),
            hostname         = f"APP{random.randint(1,10):02d}",
        )

    async def commit(self, position: str) -> None:
        scn = int(position)
        self._events_ok += 1
        await self._checkpoint.save(
            scn=scn, commit_scn=scn, event_time=datetime.now(UTC)
        )

    async def status(self) -> AdapterHealth:
        return AdapterHealth(
            status=self._status,
            last_scn=self._scn,
            last_event_time=datetime.now(UTC),
            lag_seconds=0.0,
            events_received=self._events_rx,
            events_committed=self._events_ok,
            errors=0,
            error_message=None,
            adapter_type="mock",
            database_name=self._db_name,
            uptime_seconds=time.monotonic() - self._start_time,
        )

    async def pause(self)  -> None:
        self._paused = True;  self._status = AdapterStatus.PAUSED
    async def resume(self) -> None:
        self._paused = False; self._status = AdapterStatus.RUNNING
    async def close(self)  -> None:
        self._status = AdapterStatus.STOPPED
