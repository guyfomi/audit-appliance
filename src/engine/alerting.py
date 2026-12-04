"""
AlertingService — dispatch des alertes vers les canaux configurés.

Appelé via asyncio.create_task() — non-bloquant par rapport au pipeline.
Supporte plusieurs canaux simultanément : Email, Webhook, Syslog.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing      import Protocol

from engine.models import AuditEvent, RiskLevel
from monitoring.metrics import alerts_generated

logger = logging.getLogger("audit.engine.alerting")


class AlertChannel(Protocol):
    async def send(self, alert: "Alert") -> None: ...


@dataclass
class Alert:
    event:       AuditEvent
    rule_id:     int
    rule_name:   str
    severity:    RiskLevel
    title:       str
    description: str


class AlertingService:

    def __init__(self, session) -> None:
        self._session  = session
        self._channels: list[AlertChannel] = []

    def register_channel(self, channel: AlertChannel) -> None:
        self._channels.append(channel)
        logger.info({
            "component": "alerting",
            "message":   f"Channel registered: {type(channel).__name__}",
        })

    async def dispatch(self, event: AuditEvent) -> None:
        """Envoie les alertes pour chaque règle déclenchée qui génère une alerte."""
        if not self._channels:
            return

        # Émettre une alerte uniquement si risk_level >= HIGH et raisons présentes
        if event.risk_level not in (RiskLevel.HIGH, RiskLevel.CRITICAL):
            return
        if not event.risk_reasons:
            return

        # Construire une alerte globale (une par événement, non par règle)
        alert = Alert(
            event       = event,
            rule_id     = event.risk_reasons[0].rule_id,
            rule_name   = event.risk_reasons[0].rule_name,
            severity    = event.risk_level,
            title       = (
                f"{event.risk_level.value}: {event.operation} on "
                f"{event.schema_name}.{event.table_name}"
            ),
            description = " | ".join(r.reason for r in event.risk_reasons[:3]),
        )

        for channel in self._channels:
            try:
                await channel.send(alert)
                alerts_generated.labels(severity=event.risk_level.value).inc()
            except Exception as exc:
                logger.error({
                    "component": "alerting",
                    "channel":   type(channel).__name__,
                    "message":   f"Alert send failed: {exc}",
                })
