"""
Modèles de parsing pour le format JSON natif d'OpenLogReplicator.

OLR produit des messages JSON avec ce format :
{
  "scn": 123456789,
  "tm":  "2026-11-20T15:32:18.342000Z",
  "xid": "8.23.918273",
  "op":  "U",
  "schema": "BANK",
  "table":  "CUSTOMER",
  "before": {
    "CREDIT_LIMIT": {"value": 5000000, "type": "NUMBER"},
    "STATUS":       {"value": "ACTIVE", "type": "VARCHAR2"}
  },
  "after": {
    "CREDIT_LIMIT": {"value": 8000000, "type": "NUMBER"},
    "STATUS":       {"value": "ACTIVE", "type": "VARCHAR2"}
  }
}

Références :
  https://github.com/bersler/OpenLogReplicator/blob/main/documentation/json-format.md
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime    import datetime
from typing      import Any, Optional


# ── Mapping opérations OLR → DMLOperation ────────────────────────────────────

OLR_OP_MAP: dict[str, str] = {
    "I":   "INSERT",
    "U":   "UPDATE",
    "D":   "DELETE",
    "T":   "TRUNCATE",
    "DDL": "DDL",
    # Variantes selon la version d'OLR
    "INSERT":   "INSERT",
    "UPDATE":   "UPDATE",
    "DELETE":   "DELETE",
    "TRUNCATE": "TRUNCATE",
}

# Types Oracle qui nécessitent une conversion spéciale
OLR_NUMERIC_TYPES = frozenset({
    "NUMBER", "FLOAT", "BINARY_FLOAT", "BINARY_DOUBLE",
    "INTEGER", "SMALLINT", "INT", "DECIMAL", "NUMERIC",
})
OLR_DATE_TYPES = frozenset({
    "DATE", "TIMESTAMP", "TIMESTAMP WITH TIME ZONE",
    "TIMESTAMP WITH LOCAL TIME ZONE",
})
OLR_LOB_TYPES = frozenset({
    "CLOB", "NCLOB", "BLOB", "BFILE", "XMLTYPE",
})


@dataclass
class OLRColumn:
    """Valeur d'une colonne dans le format OLR."""
    name:       str
    value:      Any             # valeur déjà convertie au type Python natif
    oracle_type: str            # type Oracle d'origine (NUMBER, VARCHAR2, etc.)
    is_null:    bool = False
    is_missing: bool = False    # colonne non capturée (LOB, type non supporté)

    @classmethod
    def from_olr(cls, name: str, col_data: Any) -> "OLRColumn":
        """
        Parse une colonne depuis le format OLR.

        OLR peut produire :
        - {"value": X, "type": "NUMBER"}    → format objet
        - null                               → valeur NULL
        - X                                  → valeur directe (ancien format)
        """
        if col_data is None:
            return cls(name=name, value=None, oracle_type="UNKNOWN", is_null=True)

        if isinstance(col_data, dict):
            raw_val    = col_data.get("value")
            ora_type   = col_data.get("type", "UNKNOWN").upper()
            is_null    = raw_val is None
            is_missing = col_data.get("unavailable", False)

            converted = _convert_olr_value(raw_val, ora_type) if not is_null else None
            return cls(
                name=name,
                value=converted,
                oracle_type=ora_type,
                is_null=is_null,
                is_missing=is_missing,
            )
        else:
            # Format direct (sans métadonnées de type)
            return cls(name=name, value=col_data, oracle_type="UNKNOWN")


@dataclass
class OLRMessage:
    """
    Message OLR complètement parsé.
    Intermédiaire avant la conversion en CDCEvent.
    """
    scn:        int
    commit_scn: Optional[int]
    timestamp:  datetime
    xid:        str             # transaction ID Oracle (ex: "8.23.918273")
    database:   str
    schema:     str
    table:      str
    operation:  str             # DMLOperation.value normalisé
    before:     dict[str, OLRColumn] = field(default_factory=dict)
    after:      dict[str, OLRColumn] = field(default_factory=dict)
    # Contexte de session Oracle (disponible selon la config OLR)
    db_user:    Optional[str] = None
    client_ip:  Optional[str] = None
    # Clé primaire extraite des colonnes PK
    primary_key: dict[str, Any] = field(default_factory=dict)
    # Raw pour débogage
    raw:        Optional[dict] = field(default=None, repr=False)


def parse_olr_message(raw: dict, database_name: str = "ORACLE") -> Optional[OLRMessage]:
    """
    Parse un message JSON brut d'OpenLogReplicator en OLRMessage.
    Retourne None si le message est invalide ou non supporté.
    """
    try:
        # Opération
        op_raw = str(raw.get("op", raw.get("operation", ""))).upper()
        operation = OLR_OP_MAP.get(op_raw)
        if not operation:
            return None

        # SCN
        scn = int(raw.get("scn", 0))
        if scn == 0:
            return None

        # Timestamp
        tm_str = raw.get("tm") or raw.get("timestamp") or raw.get("event_time")
        if not tm_str:
            from datetime import UTC
            timestamp = datetime.now(UTC)
        else:
            timestamp = _parse_olr_timestamp(str(tm_str))

        # Transaction ID
        xid = str(raw.get("xid") or raw.get("transaction_id") or f"0.0.{scn}")

        # Table
        schema = str(raw.get("schema") or raw.get("owner") or "")
        table  = str(raw.get("table")  or raw.get("name")  or "")
        db     = str(raw.get("database") or database_name)

        if not schema or not table:
            return None

        # Colonnes before / after
        before_raw = raw.get("before") or {}
        after_raw  = raw.get("after")  or {}

        before = {
            col: OLRColumn.from_olr(col, val)
            for col, val in before_raw.items()
        }
        after = {
            col: OLRColumn.from_olr(col, val)
            for col, val in after_raw.items()
        }

        # Clé primaire : OLR peut la marquer avec "pk": true dans les attributs
        primary_key = _extract_primary_key(raw, before, after, operation)

        # Contexte session (optionnel — dépend de la version OLR)
        db_user   = raw.get("user") or raw.get("db_user") or raw.get("username")
        client_ip = raw.get("client_ip") or raw.get("ip")

        return OLRMessage(
            scn=scn,
            commit_scn=int(raw["commit_scn"]) if raw.get("commit_scn") else None,
            timestamp=timestamp,
            xid=xid,
            database=db,
            schema=schema,
            table=table,
            operation=operation,
            before=before,
            after=after,
            primary_key=primary_key,
            db_user=str(db_user) if db_user else None,
            client_ip=str(client_ip) if client_ip else None,
            raw=raw,
        )

    except Exception:
        return None


# ── Helpers privés ────────────────────────────────────────────────────────────

def _convert_olr_value(value: Any, oracle_type: str) -> Any:
    """Convertit une valeur OLR au type Python natif approprié."""
    if value is None:
        return None

    if oracle_type in OLR_NUMERIC_TYPES:
        try:
            # Oracle NUMBER peut être entier ou décimal
            f = float(str(value))
            return int(f) if f == int(f) else f
        except (ValueError, TypeError):
            return value

    if oracle_type in OLR_DATE_TYPES:
        try:
            return _parse_olr_timestamp(str(value)).isoformat()
        except Exception:
            return str(value)

    if oracle_type in OLR_LOB_TYPES:
        # Les LOB sont rarement capturés en entier — retourner un marqueur
        return f"[LOB:{oracle_type}]" if value is None else str(value)[:1000]

    if oracle_type in ("RAW", "LONG RAW"):
        # Données binaires — retourner en hex
        try:
            if isinstance(value, str) and value.startswith("0x"):
                return value
            return f"0x{bytes.fromhex(str(value)).hex()}"
        except Exception:
            return str(value)

    # Par défaut : string
    return str(value) if not isinstance(value, (bool, int, float)) else value


def _parse_olr_timestamp(ts: str) -> datetime:
    """Parse les formats de timestamp produits par OLR."""
    from datetime import UTC

    formats = [
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%d-%b-%y %H.%M.%S.%f %p",   # format Oracle natif: 20-NOV-26 03.32.18.000000 PM
    ]

    ts = ts.strip()
    # Normaliser le Z final
    if ts.endswith("Z"):
        ts_normalized = ts[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(ts_normalized)
        except ValueError:
            pass

    for fmt in formats:
        try:
            dt = datetime.strptime(ts, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt
        except ValueError:
            continue

    # Dernier recours : fromisoformat
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        return datetime.now(UTC)


def _extract_primary_key(
    raw:        dict,
    before:     dict[str, OLRColumn],
    after:      dict[str, OLRColumn],
    operation:  str,
) -> dict[str, Any]:
    """
    Extrait la clé primaire depuis le message OLR.

    OLR marque les colonnes PK avec un attribut selon la version :
    - v1.3+ : champ "pk" dans le message contenant les valeurs PK
    - Ancienne version : marqueur dans les attributs de colonne
    """
    # Format OLR v1.3+ — champ dédié
    if "pk" in raw and isinstance(raw["pk"], dict):
        return {k: _convert_olr_value(v, "UNKNOWN") for k, v in raw["pk"].items()}

    # Format alternatif — colonne marquée pk=true dans le before/after
    pk_cols = {}
    for col_name, col_data in (raw.get("before") or {}).items():
        if isinstance(col_data, dict) and col_data.get("pk") is True:
            val = col_data.get("value")
            pk_cols[col_name] = _convert_olr_value(val, col_data.get("type", ""))

    if pk_cols:
        return pk_cols

    # Heuristique : colonnes nommées *_ID ou ID dans les données disponibles
    source = after if operation != "DELETE" else before
    for col_name in source:
        if col_name.upper() in ("ID", "ROWID") or col_name.upper().endswith("_ID"):
            col = source[col_name]
            if not col.is_null and col.value is not None:
                return {col_name: col.value}

    # Fallback : utiliser SCN comme identifiant unique
    return {"_scn": raw.get("scn", 0)}
