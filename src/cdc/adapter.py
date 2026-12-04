"""
CDCAdapter — interface abstraite pour tous les connecteurs CDC.

Implémenter cette interface pour ajouter un nouveau CDC.
Le moteur d'audit utilise uniquement cette interface.
"""
from __future__ import annotations

from abc      import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from enum     import Enum
from typing   import AsyncIterator, Optional

from cdc.models import CDCEvent


class AdapterStatus(str, Enum):
    STOPPED    = "STOPPED"
    CONNECTING = "CONNECTING"
    RUNNING    = "RUNNING"
    PAUSED     = "PAUSED"
    ERROR      = "ERROR"


@dataclass
class AdapterHealth:
    status:           AdapterStatus
    last_scn:         Optional[int]
    last_event_time:  Optional[datetime]
    lag_seconds:      Optional[float]
    events_received:  int
    events_committed: int
    errors:           int
    error_message:    Optional[str]
    adapter_type:     str
    database_name:    str
    uptime_seconds:   float


class CDCAdapter(ABC):
    """Interface que chaque connecteur CDC doit implémenter."""

    @abstractmethod
    async def connect(self) -> None:
        """Établit la connexion à la source CDC."""

    @abstractmethod
    async def events(self) -> AsyncIterator[Optional[CDCEvent]]:
        """
        Itérateur asynchrone d'événements CDC.
        Peut yielder None pour signaler un heartbeat (pas de données).
        Ne doit jamais lever d'exception fatale — gérer les erreurs en interne.
        """

    @abstractmethod
    async def commit(self, position: str) -> None:
        """
        Confirme qu'un événement a été traité jusqu'à cette position.
        UNIQUEMENT appelé après écriture PostgreSQL confirmée.
        """

    @abstractmethod
    async def status(self) -> AdapterHealth:
        """Retourne l'état de santé de l'adapter."""

    @abstractmethod
    async def pause(self) -> None:
        """Met l'adapter en pause (arrête la production d'événements)."""

    @abstractmethod
    async def resume(self) -> None:
        """Reprend la production d'événements après une pause."""

    @abstractmethod
    async def close(self) -> None:
        """Ferme proprement la connexion."""

    async def on_connect(self) -> None:
        """Hook appelé après connexion réussie (optionnel)."""

    async def on_reconnect(self) -> None:
        """Hook appelé après reconnexion (optionnel)."""

    async def on_error(self, exc: Exception) -> None:
        """Hook appelé sur erreur (optionnel)."""
