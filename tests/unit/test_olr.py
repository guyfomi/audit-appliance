"""
Tests unitaires — OpenLogReplicator adapter
Couvre : parsing JSON OLR, conversion OLRMessage→CDCEvent,
         types Oracle, checkpoint étendu, cas limites.
"""
from __future__ import annotations
import pytest
from datetime import datetime, UTC

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../src"))

from cdc.olr.models  import (
    parse_olr_message, OLRColumn, OLRMessage,
    _convert_olr_value, _parse_olr_timestamp,
    OLR_OP_MAP,
)
from cdc.olr.common  import olr_message_to_cdc_event
from cdc.models      import DMLOperation, ValueSource


# ── Fixtures ──────────────────────────────────────────────────────────────────

def raw_update() -> dict:
    return {
        "scn":    123456789,
        "tm":     "2026-11-20T15:32:18.342000Z",
        "xid":    "8.23.918273",
        "op":     "U",
        "schema": "BANK",
        "table":  "CUSTOMER",
        "before": {
            "CREDIT_LIMIT": {"value": 5000000, "type": "NUMBER"},
            "STATUS":        {"value": "ACTIVE",  "type": "VARCHAR2"},
        },
        "after": {
            "CREDIT_LIMIT": {"value": 8000000, "type": "NUMBER"},
            "STATUS":        {"value": "ACTIVE",  "type": "VARCHAR2"},
        },
        "pk": {"CUSTOMER_ID": "123456"},
    }


def raw_insert() -> dict:
    return {
        "scn":    100000001,
        "tm":     "2026-11-20T08:12:03Z",
        "xid":    "1.1.100001",
        "op":     "I",
        "schema": "BANK",
        "table":  "CUSTOMER",
        "before": {},
        "after": {
            "CUSTOMER_ID": {"value": 999,      "type": "NUMBER"},
            "STATUS":       {"value": "ACTIVE", "type": "VARCHAR2"},
            "CREDIT_LIMIT": {"value": 1000000, "type": "NUMBER"},
        },
        "pk": {"CUSTOMER_ID": 999},
    }


def raw_delete() -> dict:
    return {
        "scn":    200000001,
        "tm":     "2026-11-20T22:00:00Z",
        "xid":    "5.5.200001",
        "op":     "D",
        "schema": "BANK",
        "table":  "LOAN",
        "before": {
            "LOAN_ID": {"value": 777, "type": "NUMBER"},
            "AMOUNT":  {"value": 500000, "type": "NUMBER"},
        },
        "after": {},
        "pk": {"LOAN_ID": 777},
    }


# ── Tests parsing OLR ─────────────────────────────────────────────────────────

class TestParseOLRMessage:

    def test_parse_update(self):
        msg = parse_olr_message(raw_update(), "COREBANK")
        assert msg is not None
        assert msg.operation  == "UPDATE"
        assert msg.schema     == "BANK"
        assert msg.table      == "CUSTOMER"
        assert msg.scn        == 123456789
        assert msg.xid        == "8.23.918273"
        assert msg.database   == "COREBANK"

    def test_parse_insert(self):
        msg = parse_olr_message(raw_insert(), "COREBANK")
        assert msg is not None
        assert msg.operation  == "INSERT"
        assert msg.before     == {}
        assert "CREDIT_LIMIT" in msg.after

    def test_parse_delete(self):
        msg = parse_olr_message(raw_delete(), "COREBANK")
        assert msg is not None
        assert msg.operation == "DELETE"
        assert msg.after     == {}
        assert "LOAN_ID" in msg.before

    def test_parse_primary_key_from_pk_field(self):
        msg = parse_olr_message(raw_update(), "COREBANK")
        assert msg is not None
        assert msg.primary_key == {"CUSTOMER_ID": "123456"}

    def test_parse_primary_key_heuristic(self):
        """Sans champ pk, la clé est extraite par heuristique."""
        raw = raw_update()
        del raw["pk"]
        raw["after"]["CUSTOMER_ID"] = {"value": 42, "type": "NUMBER"}
        msg = parse_olr_message(raw, "COREBANK")
        assert msg is not None
        assert "CUSTOMER_ID" in msg.primary_key

    def test_parse_timestamp_z_suffix(self):
        msg = parse_olr_message(raw_update(), "COREBANK")
        assert msg is not None
        assert msg.timestamp.tzinfo is not None
        assert msg.timestamp.year == 2026
        assert msg.timestamp.month == 11
        assert msg.timestamp.day == 20

    def test_parse_unknown_operation_returns_none(self):
        raw = raw_update()
        raw["op"] = "UNKNOWN"
        msg = parse_olr_message(raw, "COREBANK")
        assert msg is None

    def test_parse_missing_scn_returns_none(self):
        raw = raw_update()
        raw["scn"] = 0
        msg = parse_olr_message(raw, "COREBANK")
        assert msg is None

    def test_parse_missing_table_returns_none(self):
        raw = raw_update()
        del raw["table"]
        msg = parse_olr_message(raw, "COREBANK")
        assert msg is None

    def test_parse_op_aliases(self):
        """OLR produit parfois 'INSERT' au lieu de 'I'."""
        for olr_op, expected in [("I", "INSERT"), ("U", "UPDATE"),
                                   ("D", "DELETE"), ("T", "TRUNCATE"),
                                   ("INSERT", "INSERT"), ("UPDATE", "UPDATE"),
                                   ("DELETE", "DELETE")]:
            assert OLR_OP_MAP.get(olr_op) == expected, f"Failed for op: {olr_op}"

    def test_parse_null_column_value(self):
        raw = raw_update()
        raw["after"]["STATUS"] = {"value": None, "type": "VARCHAR2"}
        msg = parse_olr_message(raw, "COREBANK")
        assert msg is not None
        col = msg.after["STATUS"]
        assert col.is_null is True
        assert col.value is None

    def test_parse_lob_column_marked_unavailable(self):
        raw = raw_update()
        raw["after"]["REMARKS"] = {"value": None, "type": "CLOB",
                                    "unavailable": True}
        msg = parse_olr_message(raw, "COREBANK")
        assert msg is not None
        col = msg.after["REMARKS"]
        assert col.is_missing is True

    def test_parse_number_converted_to_int(self):
        raw = raw_update()
        raw["after"]["CREDIT_LIMIT"] = {"value": 8000000.0, "type": "NUMBER"}
        msg = parse_olr_message(raw, "COREBANK")
        assert msg is not None
        # 8000000.0 → 8000000 (int)
        assert msg.after["CREDIT_LIMIT"].value == 8000000
        assert isinstance(msg.after["CREDIT_LIMIT"].value, int)

    def test_parse_decimal_number_stays_float(self):
        raw = raw_update()
        raw["after"]["RATE"] = {"value": 3.75, "type": "NUMBER"}
        msg = parse_olr_message(raw, "COREBANK")
        assert msg is not None
        assert msg.after["RATE"].value == 3.75
        assert isinstance(msg.after["RATE"].value, float)


# ── Tests OLRColumn ───────────────────────────────────────────────────────────

class TestOLRColumn:

    def test_from_dict_with_type(self):
        col = OLRColumn.from_olr("AMOUNT", {"value": 1000, "type": "NUMBER"})
        assert col.name        == "AMOUNT"
        assert col.oracle_type == "NUMBER"
        assert col.value       == 1000
        assert col.is_null     is False

    def test_from_null_dict(self):
        col = OLRColumn.from_olr("REMARKS", {"value": None, "type": "VARCHAR2"})
        assert col.is_null is True
        assert col.value   is None

    def test_from_none_top_level(self):
        col = OLRColumn.from_olr("COL", None)
        assert col.is_null is True
        assert col.value   is None

    def test_from_direct_value(self):
        """Ancien format OLR — valeur directe sans métadonnées."""
        col = OLRColumn.from_olr("NAME", "John Doe")
        assert col.value       == "John Doe"
        assert col.oracle_type == "UNKNOWN"

    def test_from_lob_unavailable(self):
        col = OLRColumn.from_olr("DOC", {"value": None, "type": "CLOB",
                                          "unavailable": True})
        assert col.is_missing  is True
        assert col.oracle_type == "CLOB"

    def test_date_converted_to_iso(self):
        col = OLRColumn.from_olr("BIRTH_DATE", {
            "value": "2000-01-15T00:00:00Z", "type": "DATE"
        })
        assert col.value is not None
        assert "2000" in str(col.value)

    def test_raw_converted_to_hex(self):
        col = OLRColumn.from_olr("HASH", {
            "value": "deadbeef", "type": "RAW"
        })
        assert col.value is not None
        assert "0x" in str(col.value) or "dead" in str(col.value).lower()


# ── Tests conversion CDCEvent ─────────────────────────────────────────────────

class TestOLRToCDCEvent:

    def test_update_produces_cdc_event(self):
        msg = parse_olr_message(raw_update(), "COREBANK")
        assert msg is not None
        event = olr_message_to_cdc_event(msg)
        assert event is not None
        assert event.operation.value == "UPDATE"
        assert event.database        == "COREBANK"
        assert event.schema          == "BANK"
        assert event.table           == "CUSTOMER"
        assert event.source_adapter  == "openlogreplicator"

    def test_primary_key_preserved(self):
        msg   = parse_olr_message(raw_update(), "COREBANK")
        event = olr_message_to_cdc_event(msg)
        assert event.primary_key == {"CUSTOMER_ID": "123456"}

    def test_before_after_values_captured(self):
        msg   = parse_olr_message(raw_update(), "COREBANK")
        event = olr_message_to_cdc_event(msg)
        assert event.before["CREDIT_LIMIT"].value  == 5_000_000
        assert event.after["CREDIT_LIMIT"].value   == 8_000_000
        assert event.before["CREDIT_LIMIT"].source == ValueSource.CAPTURED
        assert event.after["CREDIT_LIMIT"].source  == ValueSource.CAPTURED

    def test_insert_empty_before(self):
        msg   = parse_olr_message(raw_insert(), "COREBANK")
        event = olr_message_to_cdc_event(msg)
        assert event.before == {}
        assert event.operation == DMLOperation.INSERT

    def test_delete_empty_after(self):
        msg   = parse_olr_message(raw_delete(), "COREBANK")
        event = olr_message_to_cdc_event(msg)
        assert event.after == {}
        assert event.operation == DMLOperation.DELETE

    def test_lob_column_marked_unavailable(self):
        raw = raw_update()
        raw["after"]["REMARKS"] = {"value": None, "type": "CLOB",
                                    "unavailable": True}
        msg   = parse_olr_message(raw, "COREBANK")
        event = olr_message_to_cdc_event(msg)
        assert event.after["REMARKS"].source == ValueSource.UNAVAILABLE
        assert event.after["REMARKS"].value  is None

    def test_scn_preserved(self):
        msg   = parse_olr_message(raw_update(), "COREBANK")
        event = olr_message_to_cdc_event(msg)
        assert event.scn == 123456789

    def test_transaction_id_preserved(self):
        msg   = parse_olr_message(raw_update(), "COREBANK")
        event = olr_message_to_cdc_event(msg)
        assert event.transaction_id == "8.23.918273"

    def test_idempotency_key_deterministic(self):
        msg    = parse_olr_message(raw_update(), "COREBANK")
        event1 = olr_message_to_cdc_event(msg)
        event2 = olr_message_to_cdc_event(msg)
        # La clé d'idempotence doit être la même pour le même SCN + table + PK + op
        assert event1.idempotency_key == event2.idempotency_key

    def test_changed_columns_detected(self):
        """changed_columns doit détecter CREDIT_LIMIT mais pas STATUS (inchangé)."""
        msg   = parse_olr_message(raw_update(), "COREBANK")
        event = olr_message_to_cdc_event(msg)
        assert "CREDIT_LIMIT" in event.changed_columns
        assert "STATUS" not in event.changed_columns


# ── Tests _convert_olr_value ──────────────────────────────────────────────────

class TestConvertOLRValue:

    def test_number_integer(self):
        assert _convert_olr_value(5000000.0, "NUMBER") == 5000000
        assert isinstance(_convert_olr_value(5000000.0, "NUMBER"), int)

    def test_number_float(self):
        result = _convert_olr_value(3.14159, "NUMBER")
        assert abs(result - 3.14159) < 1e-5
        assert isinstance(result, float)

    def test_varchar2_string(self):
        assert _convert_olr_value("ACTIVE", "VARCHAR2") == "ACTIVE"

    def test_none_returns_none(self):
        assert _convert_olr_value(None, "NUMBER") is None
        assert _convert_olr_value(None, "VARCHAR2") is None

    def test_clob_truncated(self):
        big_text = "x" * 2000
        result   = _convert_olr_value(big_text, "CLOB")
        assert len(result) <= 1000

    def test_binary_float(self):
        result = _convert_olr_value("3.5", "BINARY_FLOAT")
        assert result == 3.5 or result == 3

    def test_unknown_type_passthrough(self):
        assert _convert_olr_value("test", "XMLTYPE_CUSTOM") == "test"


# ── Tests _parse_olr_timestamp ────────────────────────────────────────────────

class TestParseOLRTimestamp:

    def test_iso_z(self):
        dt = _parse_olr_timestamp("2026-11-20T15:32:18.342000Z")
        assert dt.year == 2026 and dt.month == 11 and dt.day == 20
        assert dt.tzinfo is not None

    def test_iso_offset(self):
        dt = _parse_olr_timestamp("2026-11-20T15:32:18+02:00")
        assert dt.tzinfo is not None

    def test_iso_no_tz(self):
        dt = _parse_olr_timestamp("2026-11-20 15:32:18")
        assert dt.tzinfo is not None   # UTC ajouté automatiquement

    def test_iso_no_tz_with_ms(self):
        dt = _parse_olr_timestamp("2026-11-20 15:32:18.342000")
        assert dt.year == 2026
        assert dt.tzinfo is not None

    def test_fallback_to_now(self):
        """Un timestamp invalide retourne datetime.now(UTC) sans lever d'exception."""
        dt = _parse_olr_timestamp("not-a-timestamp")
        assert dt.tzinfo is not None   # toujours timezone-aware


# ── Tests factory ─────────────────────────────────────────────────────────────

class TestCDCFactory:

    def _make_session(self):
        from unittest.mock import AsyncMock, MagicMock
        s = MagicMock()
        s.execute = AsyncMock(return_value=MagicMock(fetchone=lambda: None))
        s.commit  = AsyncMock()
        return s

    def test_factory_synchdb(self):
        from cdc.factory import create_adapter
        adapter = create_adapter(
            adapter_type="synchdb",
            config={"synchdb_url": "http://localhost:8080",
                    "database_name": "TESTDB"},
            database_id=1,
            db_session=self._make_session(),
        )
        from cdc.synchdb import SynchDBAdapter
        assert isinstance(adapter, SynchDBAdapter)

    def test_factory_olr_network(self):
        from cdc.factory import create_adapter
        adapter = create_adapter(
            adapter_type="openlogreplicator",
            config={"olr_host": "127.0.0.1", "olr_port": 9000,
                    "database_name": "TESTDB"},
            database_id=1,
            db_session=self._make_session(),
        )
        from cdc.olr.network_adapter import OLRNetworkAdapter
        assert isinstance(adapter, OLRNetworkAdapter)

    def test_factory_olr_file(self):
        from cdc.factory import create_adapter
        import tempfile, os
        with tempfile.TemporaryDirectory() as tmpdir:
            adapter = create_adapter(
                adapter_type="openlogreplicator-file",
                config={"olr_output_dir": tmpdir, "database_name": "TESTDB"},
                database_id=1,
                db_session=self._make_session(),
            )
        from cdc.olr.file_adapter import OLRFileAdapter
        assert isinstance(adapter, OLRFileAdapter)

    def test_factory_mock(self):
        from cdc.factory import create_adapter
        adapter = create_adapter(
            adapter_type="mock",
            config={"database_name": "TESTDB", "events_per_second": 5},
            database_id=1,
            db_session=self._make_session(),
        )
        from cdc.mock_adapter import MockAdapter
        assert isinstance(adapter, MockAdapter)

    def test_factory_unknown_raises(self):
        from cdc.factory import create_adapter
        with pytest.raises(ValueError, match="Unknown CDC adapter"):
            create_adapter(
                adapter_type="kafka",
                config={},
                database_id=1,
                db_session=self._make_session(),
            )
