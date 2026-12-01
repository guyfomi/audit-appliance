"""
OLR File Adapter — lit les fichiers JSON produits par OpenLogReplicator.

Quand OLR est configuré avec target type=FILE, il écrit des fichiers JSON
dans un répertoire. Ce module surveille ce répertoire via inotify (Linux)
ou polling, lit chaque fichier ligne par ligne et les convertit en CDCEvent.

Configuration OLR (OpenLogReplicator.json) :
    "targets": [{
        "type": "FILE",
        "path": "/var/olr/output",
        "file-size-mb": 50,
        "new-line": 1
    }]
"""
from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import time
from datetime  import datetime, UTC
from pathlib   import Path
from typing    import AsyncIterator, Optional

from cdc.adapter    import CDCAdapter, AdapterHealth, AdapterStatus
from cdc.checkpoint import CheckpointManager
from cdc.models     import CDCEvent
from cdc.exceptions import CDCConnectionError
from .models        import parse_olr_message
from .common        import olr_message_to_cdc_event

logger = logging.getLogger("audit.cdc.olr.file")

RETRY_DELAYS = [1, 2, 5, 10, 30]


class OLRFileAdapter(CDCAdapter):
    """
    CDCAdapter pour OpenLogReplicator en mode FILE.

    Surveille un répertoire de sortie OLR. Chaque fichier contient des
    événements JSON délimités par newline. Les fichiers sont traités dans
    l'ordre chronologique. La position de checkpoint inclut le nom du
    fichier en cours et l'offset en octets.
    """

    def __init__(
        self,
        output_dir:         str,
        database_name:      str,
        checkpoint_manager: CheckpointManager,
        poll_interval_ms:   int = 200,
        file_pattern:       str = "*.json",
    ) -> None:
        self._output_dir  = Path(output_dir)
        self._db_name     = database_name
        self._checkpoint  = checkpoint_manager
        self._poll_ms     = poll_interval_ms
        self._pattern     = file_pattern

        self._status      = AdapterStatus.STOPPED
        self._last_scn:   Optional[int]  = None
        self._last_file:  Optional[str]  = None   # dernier fichier traité
        self._last_offset: int           = 0       # offset dans le fichier courant
        self._events_rx   = 0
        self._events_ok   = 0
        self._errors      = 0
        self._error_msg:  Optional[str]  = None
        self._start_time  = 0.0
        self._paused      = False

    async def connect(self) -> None:
        self._start_time = time.monotonic()

        if not self._output_dir.exists():
            raise CDCConnectionError(
                f"OLR output directory not found: {self._output_dir}"
            )

        # Charger le checkpoint — il contient le fichier et l'offset
        cp = await self._checkpoint.load()
        if cp:
            self._last_scn    = cp.get("last_commit_scn")
            self._last_file   = cp.get("last_file")
            self._last_offset = int(cp.get("last_offset", 0))

        self._status = AdapterStatus.RUNNING
        logger.info({
            "component":  "cdc.olr.file",
            "message":    "OLR File adapter connected",
            "output_dir": str(self._output_dir),
            "resume_file":   self._last_file,
            "resume_offset": self._last_offset,
            "resume_scn":    self._last_scn,
        })
        await self.on_connect()

    async def events(self) -> AsyncIterator[CDCEvent]:
        retry_idx = 0

        while True:
            if self._paused:
                await asyncio.sleep(1)
                continue

            try:
                files = self._list_pending_files()

                if not files:
                    # Pas de nouveaux fichiers — attendre
                    await asyncio.sleep(self._poll_ms / 1000)
                    retry_idx = 0
                    yield None   # heartbeat
                    continue

                for filepath in files:
                    async for event in self._read_file(filepath):
                        if event:
                            yield event

                retry_idx = 0

            except Exception as exc:
                self._errors += 1
                self._error_msg = str(exc)
                self._status    = AdapterStatus.ERROR
                delay = RETRY_DELAYS[min(retry_idx, len(RETRY_DELAYS) - 1)]
                logger.error({
                    "component": "cdc.olr.file",
                    "message":   f"File read error: {exc}",
                    "retry_in":  delay,
                })
                await asyncio.sleep(delay)
                retry_idx += 1
                self._status = AdapterStatus.RUNNING

    def _list_pending_files(self) -> list[Path]:
        """
        Retourne la liste des fichiers OLR à traiter, dans l'ordre chronologique.
        Exclut les fichiers déjà complètement traités (avant le dernier fichier checkpoint).
        """
        all_files = sorted(
            self._output_dir.glob(self._pattern),
            key=lambda p: (p.stat().st_mtime, p.name),
        )

        if not self._last_file:
            return all_files

        # Trouver le fichier checkpoint dans la liste
        last_path = Path(self._last_file)
        pending = []
        found_checkpoint = False

        for f in all_files:
            if f.name == last_path.name:
                # Fichier en cours de traitement — l'inclure (offset partiel)
                pending.append(f)
                found_checkpoint = True
            elif found_checkpoint:
                # Fichiers suivants — tous à traiter
                pending.append(f)

        # Si le fichier checkpoint n'est plus là (archivé/supprimé)
        if not found_checkpoint:
            return all_files

        return pending

    async def _read_file(self, filepath: Path) -> AsyncIterator[Optional[CDCEvent]]:
        """Lit un fichier OLR ligne par ligne depuis l'offset de checkpoint."""
        is_checkpoint_file = (
            self._last_file is not None
            and Path(self._last_file).name == filepath.name
        )
        start_offset = self._last_offset if is_checkpoint_file else 0

        try:
            loop = asyncio.get_event_loop()
            with open(filepath, "rb") as f:
                f.seek(start_offset)

                while True:
                    line_bytes = await loop.run_in_executor(None, f.readline)
                    if not line_bytes:
                        # Fin de fichier — OLR écrit peut-être encore dedans
                        # Vérifier si un nouveau fichier est disponible
                        if self._is_file_complete(filepath):
                            # Fichier complet — passer au suivant
                            self._last_file   = str(filepath)
                            self._last_offset = 0
                        break

                    line = line_bytes.strip()
                    if not line:
                        continue

                    current_offset = f.tell()
                    self._events_rx += 1

                    event = self._parse_line(line, str(filepath), current_offset)
                    if event:
                        yield event
                    else:
                        yield None

        except FileNotFoundError:
            # Fichier supprimé pendant la lecture — normal pour les archives
            logger.warning({
                "component": "cdc.olr.file",
                "message":   f"File disappeared: {filepath}",
            })

    def _parse_line(self, line: bytes, filepath: str, offset: int) -> Optional[CDCEvent]:
        """Parse une ligne JSON OLR."""
        try:
            raw = json.loads(line.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            self._errors += 1
            logger.warning({
                "component": "cdc.olr.file",
                "message":   f"JSON error at {filepath}:{offset}: {exc}",
            })
            return None

        msg = parse_olr_message(raw, self._db_name)
        if msg is None:
            return None

        # Mettre à jour la position courante
        self._last_file   = filepath
        self._last_offset = offset
        if msg.scn:
            self._last_scn = msg.scn

        return olr_message_to_cdc_event(msg)

    def _is_file_complete(self, filepath: Path) -> bool:
        """
        Détermine si OLR a terminé d'écrire dans ce fichier.
        OLR crée un nouveau fichier quand l'ancien atteint file-size-mb.
        On considère un fichier complet s'il n'a pas été modifié depuis 5s
        ET qu'un fichier plus récent existe.
        """
        try:
            mtime = filepath.stat().st_mtime
            age   = time.time() - mtime
            if age < 5:
                return False

            # Chercher un fichier plus récent
            newer = [
                f for f in self._output_dir.glob(self._pattern)
                if f.name != filepath.name and f.stat().st_mtime > mtime
            ]
            return len(newer) > 0
        except FileNotFoundError:
            return True

    async def commit(self, position: str) -> None:
        """
        Position format : "scn:filepath:offset"
        ex: "123456789:/var/olr/output/olr_001.json:4096"
        """
        parts = position.split(":", 2)
        if len(parts) == 3:
            scn    = int(parts[0])
            fpath  = parts[1]
            offset = int(parts[2])
        else:
            scn    = int(position)
            fpath  = self._last_file or ""
            offset = self._last_offset

        self._last_scn    = scn
        self._last_file   = fpath
        self._last_offset = offset
        self._events_ok  += 1

        # Sauvegarder le checkpoint étendu (avec fichier + offset)
        await self._checkpoint.save_extended(
            scn=scn, commit_scn=scn,
            event_time=datetime.now(UTC),
            extra={"last_file": fpath, "last_offset": offset},
        )

    async def status(self) -> AdapterHealth:
        return AdapterHealth(
            status=self._status,
            last_scn=self._last_scn,
            last_event_time=None,
            lag_seconds=self._estimate_lag(),
            events_received=self._events_rx,
            events_committed=self._events_ok,
            errors=self._errors,
            error_message=self._error_msg,
            adapter_type="openlogreplicator-file",
            database_name=self._db_name,
            uptime_seconds=time.monotonic() - self._start_time,
        )

    def _estimate_lag(self) -> Optional[float]:
        """Estime le lag en secondes depuis la date de modification du dernier fichier."""
        if not self._last_file:
            return None
        try:
            p = Path(self._last_file)
            if p.exists():
                return round(time.time() - p.stat().st_mtime, 1)
        except Exception:
            pass
        return None

    async def pause(self) -> None:
        self._paused = True
        self._status = AdapterStatus.PAUSED

    async def resume(self) -> None:
        self._paused = False
        self._status = AdapterStatus.RUNNING

    async def close(self) -> None:
        self._status = AdapterStatus.STOPPED
        logger.info({
            "component": "cdc.olr.file",
            "message":   "OLR File adapter closed",
            "events_rx": self._events_rx,
            "events_ok": self._events_ok,
        })
