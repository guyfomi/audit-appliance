"""
Risk Engine — évaluation des règles de risque sur chaque AuditEvent.

Évaluateurs disponibles :
  TABLE_SENSITIVITY, OPERATION_TYPE, TIME_WINDOW, VALUE_CHANGE,
  VOLUME_THRESHOLD, UNUSUAL_USER, IP_RANGE, COMPOSITE
"""
from __future__ import annotations

import ipaddress
import logging
import math
from datetime import datetime, UTC
from typing   import Any, Optional

from sqlalchemy        import text
from sqlalchemy.ext.asyncio import AsyncSession

from engine.models import AuditEvent, RiskLevel, RiskReason

logger = logging.getLogger("audit.engine.risk")


def _score_to_level(score: int) -> RiskLevel:
    if score >= 75: return RiskLevel.CRITICAL
    if score >= 50: return RiskLevel.HIGH
    if score >= 25: return RiskLevel.MEDIUM
    return RiskLevel.LOW


def _level_rank(level: RiskLevel) -> int:
    return {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}[level.value]


class RiskEngine:

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._rules:  list[dict] = []

    async def load_rules(self) -> None:
        rows = await self._session.execute(text("""
            SELECT id, name, rule_type, conditions, risk_score_add,
                   risk_level_min, generate_alert, priority
            FROM audit_rule
            WHERE is_active = TRUE
            ORDER BY priority ASC, id ASC
        """))
        self._rules = [dict(r._mapping) for r in rows.fetchall()]
        logger.info({"component": "risk", "message": f"Loaded {len(self._rules)} rules"})

    async def evaluate(self, event: AuditEvent) -> None:
        """Évalue toutes les règles actives et met à jour event.risk_score / risk_level."""
        total_score = 0
        max_level   = RiskLevel.LOW
        reasons: list[RiskReason] = []

        for rule in self._rules:
            cond = rule["conditions"] or {}
            triggered, reason = await self._eval_rule(event, cond)
            if not triggered:
                continue

            score_add = int(rule["risk_score_add"])
            total_score = min(100, total_score + score_add)

            rule_level = RiskLevel(rule["risk_level_min"])
            if _level_rank(rule_level) > _level_rank(max_level):
                max_level = rule_level

            reasons.append(RiskReason(
                rule_id            = int(rule["id"]),
                rule_name          = rule["name"],
                score_contribution = score_add,
                reason             = reason,
            ))

        event.risk_score   = total_score
        event.risk_level   = max(
            _score_to_level(total_score),
            max_level,
            key=_level_rank,
        )
        event.risk_reasons = reasons

    async def _eval_rule(self, event: AuditEvent, cond: dict) -> tuple[bool, str]:
        rule_type = str(cond.get("type", "")).upper()
        dispatchers = {
            "TABLE_SENSITIVITY":  self._eval_table_sensitivity,
            "OPERATION_TYPE":     self._eval_operation_type,
            "TIME_WINDOW":        self._eval_time_window,
            "VALUE_CHANGE":       self._eval_value_change,
            "VOLUME_THRESHOLD":   self._eval_volume_threshold,
            "UNUSUAL_USER":       self._eval_unusual_user,
            "IP_RANGE":           self._eval_ip_range,
            "COMPOSITE":          self._eval_composite,
        }
        fn = dispatchers.get(rule_type)
        if fn:
            try:
                return await fn(event, cond)
            except Exception as exc:
                logger.debug({"component": "risk", "message": f"Rule eval error: {exc}"})
        return False, ""

    # ── Évaluateurs ───────────────────────────────────────────────────────────

    async def _eval_table_sensitivity(self, event: AuditEvent, cond: dict) -> tuple[bool, str]:
        required = str(cond.get("require", "sensitive")).lower()
        row = await self._session.execute(text("""
            SELECT is_sensitive, sensitivity_level
            FROM audit_table_config
            WHERE database_id = :db AND schema_name = :s AND table_name = :t LIMIT 1
        """), {"db": event.database_id, "s": event.schema_name, "t": event.table_name})
        r = row.fetchone()
        if not r:
            return False, ""
        is_sensitive    = r[0]
        sensitivity_lvl = (r[1] or "").lower()

        if required == "critical" and sensitivity_lvl == "critical":
            return True, f"Table {event.schema_name}.{event.table_name} is critical"
        if required == "sensitive" and is_sensitive:
            return True, f"Table {event.schema_name}.{event.table_name} is sensitive"
        return False, ""

    async def _eval_operation_type(self, event: AuditEvent, cond: dict) -> tuple[bool, str]:
        ops = [o.upper() for o in (cond.get("operations") or [])]
        if event.operation.upper() in ops:
            return True, f"Operation {event.operation} in monitored list: {ops}"
        return False, ""

    async def _eval_time_window(self, event: AuditEvent, cond: dict) -> tuple[bool, str]:
        work_start = cond.get("work_start", [8, 0])
        work_end   = cond.get("work_end",   [18, 0])
        work_days  = set(cond.get("work_days", [0, 1, 2, 3, 4]))   # 0=lundi ISO

        dt      = event.event_time
        hour    = dt.hour + dt.minute / 60
        weekday = dt.weekday()   # 0=lundi

        in_hours = (
            weekday in work_days
            and (work_start[0] + work_start[1] / 60) <= hour < (work_end[0] + work_end[1] / 60)
        )
        if not in_hours:
            return True, f"Event outside business hours ({dt.strftime('%a %H:%M UTC')})"
        return False, ""

    async def _eval_value_change(self, event: AuditEvent, cond: dict) -> tuple[bool, str]:
        col       = str(cond.get("column", "")).upper()
        threshold = float(cond.get("threshold_pct", 50))
        direction = str(cond.get("direction", "any")).lower()

        bval = event.before_data.get(col)
        aval = event.after_data.get(col)
        if bval is None or aval is None:
            return False, ""
        try:
            before_f = float(bval)
            after_f  = float(aval)
            if before_f == 0:
                return False, ""
            pct = (after_f - before_f) / abs(before_f) * 100
            if direction == "increase" and pct >= threshold:
                return True, f"{col} increased by {pct:.0f}% (threshold: {threshold}%)"
            if direction == "decrease" and pct <= -threshold:
                return True, f"{col} decreased by {abs(pct):.0f}% (threshold: {threshold}%)"
            if direction == "any" and abs(pct) >= threshold:
                return True, f"{col} changed by {pct:.0f}% (threshold: {threshold}%)"
        except (TypeError, ValueError):
            pass
        return False, ""

    async def _eval_volume_threshold(self, event: AuditEvent, cond: dict) -> tuple[bool, str]:
        max_events     = int(cond.get("max_events", 100))
        window_minutes = int(cond.get("window_minutes", 1))

        row = await self._session.execute(text("""
            SELECT COUNT(*) FROM audit_event
            WHERE database_id = :db
              AND schema_name  = :s
              AND table_name   = :t
              AND event_time   >= now() - :w * interval '1 minute'
        """), {
            "db": event.database_id,
            "s":  event.schema_name,
            "t":  event.table_name,
            "w":  window_minutes,
        })
        count = row.scalar() or 0
        if count >= max_events:
            return True, f"{count} events in {window_minutes}min (threshold: {max_events})"
        return False, ""

    async def _eval_unusual_user(self, event: AuditEvent, cond: dict) -> tuple[bool, str]:
        if not event.db_username:
            return False, ""
        row = await self._session.execute(text("""
            SELECT event_count FROM audit_db_user
            WHERE database_id = :db AND username = :u LIMIT 1
        """), {"db": event.database_id, "u": event.db_username})
        r = row.fetchone()
        # Seuil : moins de 5 événements = utilisateur inhabituel sur cette base
        if r is None or r[0] < 5:
            return True, f"Unusual user '{event.db_username}' on {event.table_name}"
        return False, ""

    async def _eval_ip_range(self, event: AuditEvent, cond: dict) -> tuple[bool, str]:
        if not event.client_ip:
            return False, ""
        try:
            ip = ipaddress.ip_address(event.client_ip)
        except ValueError:
            return False, ""

        blocked  = cond.get("blocked_ranges",  [])
        allowed  = cond.get("allowed_ranges",  [])

        for cidr in blocked:
            try:
                if ip in ipaddress.ip_network(cidr, strict=False):
                    return True, f"IP {event.client_ip} in blocked range {cidr}"
            except ValueError:
                pass

        if allowed:
            for cidr in allowed:
                try:
                    if ip in ipaddress.ip_network(cidr, strict=False):
                        return False, ""
                except ValueError:
                    pass
            return True, f"IP {event.client_ip} not in any allowed range"

        return False, ""

    async def _eval_composite(self, event: AuditEvent, cond: dict) -> tuple[bool, str]:
        logic      = str(cond.get("logic", "AND")).upper()
        conditions = cond.get("conditions", [])
        results    = []
        reasons    = []

        for sub_cond in conditions:
            triggered, reason = await self._eval_rule(event, sub_cond)
            results.append(triggered)
            if triggered:
                reasons.append(reason)

        if logic == "AND" and all(results):
            return True, " AND ".join(reasons)
        if logic == "OR" and any(results):
            return True, " OR ".join(reasons)
        return False, ""
