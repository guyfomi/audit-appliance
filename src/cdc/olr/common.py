"""
Fonctions communes aux adaptateurs OLR.
Conversion OLRMessage → CDCEvent normalisé.
"""
from __future__ import annotations

import uuid
from typing import Optional

from cdc.models import CDCEvent, ColumnValue, DMLOperation, ValueSource
from .models    import OLRMessage, OLRColumn, OLR_LOB_TYPES


def olr_message_to_cdc_event(msg: OLRMessage) -> Optional[CDCEvent]:
    """
    Convertit un OLRMessage en CDCEvent normalisé.
    C'est le seul endroit où le format OLR est traduit vers le format interne.
    Le moteur d'audit ne connaît jamais OLRMessage directement.
    """
    try:
        # Opération
        try:
            operation = DMLOperation(msg.operation)
        except ValueError:
            return None

        # Before / After — conserver la distinction CAPTURED / UNAVAILABLE
        before = _cols_to_column_values(msg.before)
        after  = _cols_to_column_values(msg.after)

        # Position de checkpoint — format "scn:filepath:offset" ou juste "scn"
        source_position = str(msg.scn)

        return CDCEvent(
            event_id         = str(uuid.uuid4()),
            source_adapter   = "openlogreplicator",
            source_position  = source_position,
            database         = msg.database,
            schema           = msg.schema,
            table            = msg.table,
            operation        = operation,
            transaction_id   = msg.xid,
            scn              = msg.scn,
            commit_scn       = msg.commit_scn or msg.scn,
            event_time       = msg.timestamp,
            commit_time      = msg.timestamp,
            primary_key      = msg.primary_key,
            before           = before,
            after            = after,
            db_user          = msg.db_user,
            client_identifier = None,
            module           = "ORACLE",
            action           = msg.operation,
            client_ip        = msg.client_ip,
            hostname         = None,
            extra            = {"olr_xid": msg.xid},
        )
    except Exception:
        return None


def _cols_to_column_values(
    cols: dict[str, OLRColumn],
) -> dict[str, ColumnValue]:
    """
    Traduit un dict OLRColumn en dict ColumnValue (format CDCEvent).

    Règles :
    - Colonne capturée normalement → CAPTURED
    - Colonne LOB non capturée    → UNAVAILABLE (ne pas inventer la valeur)
    - Colonne marquée is_missing  → UNAVAILABLE
    - Colonne NULL                → CAPTURED avec value=None
    """
    result: dict[str, ColumnValue] = {}

    for col_name, col in cols.items():
        if col.is_missing or col.oracle_type.upper() in OLR_LOB_TYPES:
            # LOB ou colonne non disponible — UNAVAILABLE
            source = ValueSource.UNAVAILABLE
            value  = None
        else:
            source = ValueSource.CAPTURED
            value  = col.value  # déjà converti au type Python dans OLRColumn.from_olr

        result[col_name] = ColumnValue(value=value, source=source)

    return result
