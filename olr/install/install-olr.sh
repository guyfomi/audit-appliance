#!/usr/bin/env bash
# =============================================================================
# OpenLogReplicator — Script d'installation
# Oracle Data Audit & Forensics Appliance
#
# Usage : sudo bash olr/install/install-olr.sh [--mode network|file]
# --mode network : OLR envoie les événements via socket TCP (défaut)
# --mode file    : OLR écrit des fichiers JSON dans un répertoire
# =============================================================================

set -euo pipefail

#OCI_PATH=/opt/oracle/instantclient
OLR_VERSION="1.4.0"
OLR_HOME="/opt/olr"
OLR_USER="olr"
OLR_REPO="https://github.com/bersler/OpenLogReplicator.git"
OLR_PORT=9000
MODE="${1:---mode}"
MODE_VALUE="${2:-network}"
if [[ "${MODE}" == "--mode" ]]; then
    OUTPUT_MODE="${MODE_VALUE}"
else
    OUTPUT_MODE="network"
fi

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; NC='\033[0m'

info()    { echo -e "${GREEN}[INFO]${NC}  $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error()   { echo -e "${RED}[ERROR]${NC} $*" >&2; exit 1; }
section() { echo -e "\n${BLUE}══ $* ══${NC}"; }

[[ $EUID -ne 0 ]] && error "Exécuter en tant que root"

# ── Lire la configuration Oracle ──────────────────────────────────────────────
load_config() {
    if [[ -f /opt/audit-appliance/config/appliance.env ]]; then
        source /opt/audit-appliance/config/appliance.env
    fi
    if [[ -f /opt/audit-appliance/config/.oracle_secrets ]]; then
        source /opt/audit-appliance/config/.oracle_secrets
    fi
    ORA_HOST="${ORACLE_HOST:-oracle-host.internal}"
    ORA_PORT="${ORACLE_PORT:-1521}"
    ORA_SERVICE="${ORACLE_SERVICE:-COREBANK}"
    ORA_USER="${ORACLE_USER:-olr_user}"
    ORA_PASS="${ORACLE_PASS:-}"

    if [[ -z "${ORA_PASS}" ]]; then
        if [[ -t 0 ]]; then
            read -rsp "  Mot de passe Oracle (utilisateur ${ORA_USER}): " ORA_PASS
            echo ""
        fi
    fi
}

# ── Dépendances système ───────────────────────────────────────────────────────
install_dependencies() {
    section "Dépendances système"
    apt-get update -qq
    apt-get install -y --no-install-recommends \
        build-essential cmake git \
        libprotobuf-dev protobuf-compiler \
        rapidjson-dev \
        libaio-dev \
        libasan5 \
        libtool \
        pkg-config \
        2>&1 | grep -v "^Get\|^Fetched\|^Reading\|^Building"
    info "Dépendances installées"
}

# ── Utilisateur et répertoires ────────────────────────────────────────────────
create_structure() {
    section "Création de la structure OLR"

    if ! id "${OLR_USER}" &>/dev/null; then
        useradd --system \
            --home-dir "${OLR_HOME}" \
            --shell /bin/false \
            --comment "OpenLogReplicator CDC" \
            "${OLR_USER}"
        info "Utilisateur '${OLR_USER}' créé"
    fi

    mkdir -p "${OLR_HOME}"/{bin,config,checkpoint,output,logs,schema}
    chown -R "${OLR_USER}:${OLR_USER}" "${OLR_HOME}"
    chmod 750 "${OLR_HOME}/config"

    # Répertoires de sortie (mode fichier)
    mkdir -p /var/olr/{output,checkpoint}
    chown -R "${OLR_USER}:${OLR_USER}" /var/olr

    info "Structure créée dans ${OLR_HOME}"
}

# ── Compilation OpenLogReplicator ─────────────────────────────────────────────
build_olr() {
    section "Compilation OpenLogReplicator ${OLR_VERSION}"

    local build_dir="/tmp/olr-build"
    rm -rf "${build_dir}"
    mkdir -p "${build_dir}"

    info "Clonage du dépôt..."
    git clone --depth=1 --branch "v${OLR_VERSION}" \
        "${OLR_REPO}" "${build_dir}" 2>&1 | tail -3 \
        || git clone --depth=1 "${OLR_REPO}" "${build_dir}" 2>&1 | tail -3

    info "Compilation (peut prendre 5-10 minutes)..."
    cd "${build_dir}"
    mkdir -p build && cd build

    # Détecter le client Oracle Instant Client (si installé)
    OCI_PATH=""
    for candidate in /opt/oracle/instantclient* /usr/lib/oracle/*/client64 /opt/instantclient*; do
        if [[ -d "${candidate}" && -f "${candidate}/sdk/include/oci.h" ]]; then
            OCI_PATH="${candidate}"
            break
        fi
    done

    CMAKE_ARGS=(
        -DWITH_PROTOBUF=0
        -DWITH_RDKAFKA=0
        -DWITH_RAPIDJSON=/usr
        -DCMAKE_BUILD_TYPE=Release
        -DCMAKE_INSTALL_PREFIX="${OLR_HOME}"
    )

    if [[ -n "${OCI_PATH}" ]]; then
        CMAKE_ARGS+=(-DWITH_OCI="${OCI_PATH}")
        info "Oracle Instant Client détecté : ${OCI_PATH}"
    else
        CMAKE_ARGS+=(-DWITH_OCI=0)
        warn "Oracle Instant Client non trouvé — compilation sans OCI"
    fi

    cmake .. "${CMAKE_ARGS[@]}" 2>&1 | tail -5

    make -j"$(nproc)" 2>&1 | tail -10
    make install 2>&1 | tail -5 || true

    # Copier le binaire
    if [[ -f "${OLR_HOME}/bin/OpenLogReplicator" ]]; then
        info "OpenLogReplicator compilé et installé"
    else
        # Fallback : chercher le binaire
        find "${build_dir}" -name "OpenLogReplicator" -type f -exec \
            cp {} "${OLR_HOME}/bin/" \; 2>/dev/null || true
        warn "Binaire copié manuellement"
    fi

    chown "${OLR_USER}:${OLR_USER}" "${OLR_HOME}/bin/OpenLogReplicator" 2>/dev/null || true
    chmod 750 "${OLR_HOME}/bin/OpenLogReplicator" 2>/dev/null || true
    rm -rf "${build_dir}"
    info "Compilation terminée"
}

# ── Configuration OLR ─────────────────────────────────────────────────────────
write_config() {
    section "Configuration OpenLogReplicator (mode: ${OUTPUT_MODE})"

    # Lire les tables configurées dans l'appliance
    local tables_json=""
    if command -v psql &>/dev/null && [[ -f /opt/audit-appliance/config/.pgpass ]]; then
        tables_json=$(PGPASSFILE=/opt/audit-appliance/config/.pgpass \
            psql -h localhost -U audit -d audit -t -A -c \
            "SELECT json_agg(json_build_object('owner', schema_name, 'table', table_name))
             FROM audit_table_config WHERE database_id = 1" 2>/dev/null \
            | head -1)
    fi

    if [[ -z "${tables_json}" ]] || [[ "${tables_json}" == "null" ]]; then
        tables_json='[
          {"owner": "BANK", "table": "CUSTOMER"},
          {"owner": "BANK", "table": "ACCOUNT"},
          {"owner": "BANK", "table": "LOAN"},
          {"owner": "BANK", "table": "TRANSACTION"},
          {"owner": "BANK", "table": "COLLATERAL"}
        ]'
    fi

    # Construire le bloc target selon le mode
    local target_block=""
    if [[ "${OUTPUT_MODE}" == "network" ]]; then
        target_block=$(cat << TBLOCK
    {
      "alias": "audit-network",
      "type": "NETWORK",
      "host": "127.0.0.1",
      "port": ${OLR_PORT},
      "timestamp": "iso8601",
      "format": {
        "type": "json",
        "db-format": 1,
        "attributes": 1,
        "interval-dts": 1,
        "interval-ytm": 1,
        "timestamp": "iso8601",
        "timestamp-tz": "iso8601",
        "character": "escape",
        "scn": 1,
        "op": 1,
        "columns": 1,
        "op-type": "text",
        "unknown-type": 1,
        "unknown-columns": 1
      }
    }
TBLOCK
)
    else
        target_block=$(cat << TBLOCK
    {
      "alias": "audit-files",
      "type": "FILE",
      "path": "/var/olr/output",
      "file-size-mb": 50,
      "new-line": 1,
      "format": {
        "type": "json",
        "db-format": 1,
        "attributes": 1,
        "timestamp": "iso8601",
        "timestamp-tz": "iso8601",
        "scn": 1,
        "op": 1,
        "columns": 1,
        "op-type": "text",
        "unknown-type": 1
      }
    }
TBLOCK
)
    fi

    cat > "${OLR_HOME}/config/OpenLogReplicator.json" << JSONEOF
{
  "version": "${OLR_VERSION}",
  "dump-log-columns": 0,
  "log-level": 2,
  "checkpoint-interval-s": 30,
  "checkpoint-interval-mb": 100,
  "sources": [
    {
      "alias": "${ORA_SERVICE}",
      "type": "ORACLE",
      "memory-min-mb": 256,
      "memory-max-mb": 1024,
      "read-redo-log": 1,
      "con-string": "//${ORA_HOST}:${ORA_PORT}/${ORA_SERVICE}",
      "user": "${ORA_USER}",
      "password": "${ORA_PASS}",
      "start-scn": 0,
      "suppress-redundant-columns": 1,
      "timestamp-tz": "UTC",
      "checkpoint": {
        "path": "${OLR_HOME}/checkpoint",
        "file": "${ORA_SERVICE}.json"
      },
      "filter": {
        "table": ${tables_json}
      }
    }
  ],
  "targets": [
    ${target_block}
  ]
}
JSONEOF

    chmod 600 "${OLR_HOME}/config/OpenLogReplicator.json"
    chown "${OLR_USER}:${OLR_USER}" "${OLR_HOME}/config/OpenLogReplicator.json"
    info "Configuration écrite : ${OLR_HOME}/config/OpenLogReplicator.json"
}

# ── Service systemd ───────────────────────────────────────────────────────────
install_service() {
    section "Service systemd OpenLogReplicator"

    cat > /etc/systemd/system/openlogreplicator.service << EOF
[Unit]
Description=OpenLogReplicator Oracle CDC Connector v${OLR_VERSION}
After=network-online.target
Wants=network-online.target
Documentation=file://${OLR_HOME}/docs/OPENLOGREPLICATOR.md

[Service]
Type=exec
User=${OLR_USER}
Group=${OLR_USER}
WorkingDirectory=${OLR_HOME}

ExecStart=${OLR_HOME}/bin/OpenLogReplicator \\
    --config ${OLR_HOME}/config/OpenLogReplicator.json

ExecStop=/bin/kill -TERM \$MAINPID

Restart=on-failure
RestartSec=15
StartLimitInterval=300
StartLimitBurst=5

StandardOutput=journal
StandardError=journal
SyslogIdentifier=openlogreplicator

NoNewPrivileges=yes
PrivateTmp=no
ReadWritePaths=${OLR_HOME}/checkpoint
ReadWritePaths=${OLR_HOME}/logs
ReadWritePaths=/var/olr

LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable openlogreplicator
    info "Service systemd installé"
}

# ── Mise à jour de la configuration de l'appliance ───────────────────────────
update_appliance_config() {
    section "Mise à jour de la configuration de l'appliance"

    local env_file="/opt/audit-appliance/config/appliance.env"
    if [[ -f "${env_file}" ]]; then
        # Supprimer les anciennes valeurs CDC
        sed -i '/^CDC_ADAPTER=/d'            "${env_file}"
        sed -i '/^SYNCHDB_URL=/d'            "${env_file}"
        sed -i '/^SYNCHDB_API_KEY=/d'        "${env_file}"
        sed -i '/^OLR_MODE=/d'               "${env_file}"
        sed -i '/^OLR_HOST=/d'               "${env_file}"
        sed -i '/^OLR_PORT=/d'               "${env_file}"
        sed -i '/^OLR_OUTPUT_DIR=/d'         "${env_file}"
        sed -i '/^OLR_DATABASE_NAME=/d'      "${env_file}"
        sed -i '/^OLR_CHECKPOINT_FILE=/d'    "${env_file}"
        sed -i '/^OLR_POLL_INTERVAL_MS=/d'   "${env_file}"

        # Ajouter les nouvelles valeurs
        cat >> "${env_file}" << ENVEOF

# ── OpenLogReplicator CDC ─────────────────────────────────────────────────────
CDC_ADAPTER=openlogreplicator
OLR_MODE=${OUTPUT_MODE}
OLR_HOST=127.0.0.1
OLR_PORT=${OLR_PORT}
OLR_OUTPUT_DIR=/var/olr/output
OLR_DATABASE_NAME=${ORA_SERVICE}
OLR_CHECKPOINT_FILE=/var/lib/audit-appliance/checkpoints/olr.checkpoint
OLR_POLL_INTERVAL_MS=200
OLR_RECONNECT_DELAY_S=5
ENVEOF
        info "Configuration de l'appliance mise à jour"
    else
        warn "Fichier appliance.env non trouvé — configurer manuellement"
    fi
}

# ── Vérification ──────────────────────────────────────────────────────────────
verify() {
    section "Vérification"

    if [[ -f "${OLR_HOME}/bin/OpenLogReplicator" ]]; then
        info "Binaire : ${OLR_HOME}/bin/OpenLogReplicator"
        local ver
        ver=$("${OLR_HOME}/bin/OpenLogReplicator" --version 2>&1 | head -1 || echo "version inconnue")
        info "Version : ${ver}"
    else
        warn "Binaire non trouvé — vérifier la compilation"
    fi

    if [[ -f "${OLR_HOME}/config/OpenLogReplicator.json" ]]; then
        python3 -m json.tool "${OLR_HOME}/config/OpenLogReplicator.json" > /dev/null \
            && info "Configuration JSON : valide" \
            || warn "Configuration JSON : invalide"
    fi
}

# ── Main ──────────────────────────────────────────────────────────────────────
main() {
    echo ""
    echo -e "${BLUE}╔══════════════════════════════════════════════════════════════╗${NC}"
    echo -e "${BLUE}║   OpenLogReplicator — Installation (mode: ${OUTPUT_MODE})          ║${NC}"
    echo -e "${BLUE}╚══════════════════════════════════════════════════════════════╝${NC}"
    echo ""

    load_config
    install_dependencies
    create_structure
    build_olr
    write_config
    install_service
    update_appliance_config
    verify

    echo ""
    echo -e "${GREEN}╔══════════════════════════════════════════════════════════════╗${NC}"
    echo -e "${GREEN}║   OpenLogReplicator installé                                ║${NC}"
    echo -e "${GREEN}╠══════════════════════════════════════════════════════════════╣${NC}"
    echo -e "${GREEN}║                                                              ║${NC}"
    echo -e "${GREEN}║   Démarrer OLR   : systemctl start openlogreplicator        ║${NC}"
    echo -e "${GREEN}║   Redémarrer CDC : systemctl restart audit-cdc              ║${NC}"
    echo -e "${GREEN}║   Logs OLR       : journalctl -u openlogreplicator -f       ║${NC}"
    echo -e "${GREEN}║   Logs CDC       : journalctl -u audit-cdc -f               ║${NC}"
    echo -e "${GREEN}║                                                              ║${NC}"
    echo -e "${GREEN}║   Config OLR   : ${OLR_HOME}/config/OpenLogReplicator.json   ║${NC}"
    echo -e "${GREEN}╚══════════════════════════════════════════════════════════════╝${NC}"
    echo ""
}

main "$@"
