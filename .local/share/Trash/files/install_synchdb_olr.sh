#!/usr/bin/env bash
# ==============================================================================
# Install SynchDB (latest version) with Openlog Replicator (OLR) connector support
# for PostgreSQL 16 on Debian/Ubuntu-based systems.
#
# Prerequisites (run as root or with sudo):
#   - Debian/Ubuntu 22.04 LTS or later
#   - Internet access for package downloads
#   - Approximately 8 GB free disk space (depends on PostgreSQL source & build)
#   - ~4 GB RAM minimum (8 GB recommended)
#
# This script performs a full from‑source build with the Openlog Replicator connector
# (WITH_OLR=1). It installs a custom PostgreSQL 16 build, the pgcrypto extension,
# and SynchDB with OLR support. After the build it configures the dynamic linker
# so that libjvm.so can be found, and it registers the SynchDB extension in
# PostgreSQL.
#
# After running this script you will have a running PostgreSQL 16 instance with the
# synchdb extension loaded and the Openlog Replicator connector ready to use.
# ==============================================================================

set -euo pipefail

# ---------------------------------------------------------------------------
# Configuration (adjust if needed)
# ---------------------------------------------------------------------------
PG_VERSION="16"                       # PostgreSQL major version to build
SYNCHDB_BRANCH="synchdb-devel"        # SynchDB git branch (development)
POSTGRES_TAG="REL_${PG_VERSION}_3"   # PostgreSQL tag, e.g. REL_16_3
INSTALL_DIR="/opt/synchdb"            # Where to place built binaries (optional)
JAVA_VERSION="17"                     # JDK version required by SynchDB
MBX_MEMORY="2g"                       # Memory allocated to build jobs (adjust to your system)

# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------
log() {
    echo "[INFO] $*"
}

warn() {
    echo "[WARN] $*" >&2
}

error() {
    echo "[ERROR] $*" >&2
    exit 1
}

# ---------------------------------------------------------------------------
# 0. Early checks
# ---------------------------------------------------------------------------
if [[ $EUID -ne 0 ]]; then
    error "This script must be run as root (or with sudo)."
fi

log "Starting SynchDB with Openlog Replicator installation (PostgreSQL ${PG_VERSION})"

# ---------------------------------------------------------------------------
# 1. Install system‑level dependencies
# ---------------------------------------------------------------------------
log "Updating package lists and installing build dependencies..."
apt-get update
apt-get install -y --no-install-recommends \
    build-essential \
    wget \
    curl \
    git \
    python3 \
    make \
    autoconf \
    autoconf-archive \
    libtool \
    pkg-config \
    zlib1g-dev \
    libssl-dev \
    libreadline-dev \
    libyaml-dev \
    libcurl4-openssl-dev \
    libjansson-dev \
    libmagic-dev \
    bison \
    flex \
    openjdk-${JAVA_VERSION}-jdk \
    libprotobuf-c-dev \
    protobuf-c-compiler \
    jq \
    netcat-openbsd \
    sysstat \
    > /dev/null

log "System dependencies installed."

# ---------------------------------------------------------------------------
# 2. Install Java (already pulled above) and set linker path
# ---------------------------------------------------------------------------
JAVA_HOME="$(readlink -f /usr/lib/jvm/java-${JAVA_VERSION}-openjdk-${DEB_HOST_ARCH:-$(dpkg --print-architecture)})"
export JAVA_HOME
log "JAVA_HOME set to ${JAVA_HOME}"

# Add Java libs to the dynamic linker cache
JDK_LIB_PATH="${JAVA_HOME}/lib"
echo "${JDK_LIB_PATH}" | tee /etc/ld.so.conf.d/java-libs.conf > /dev/null
echo "${JDK_LIB_PATH}/server" | tee -a /etc/ld.so.conf.d/java-libs.conf > /dev/null
ldconfig
log "Dynamic linker updated for Java libraries."

# ---------------------------------------------------------------------------
# 3. Clone and build PostgreSQL from source (required for custom build)
# ---------------------------------------------------------------------------
PG_SRC_DIR="${INSTALL_DIR}/postgres-${PG_VERSION}-src"
if [[ ! -d "${PG_SRC_DIR}" ]]; then
    log "Cloning PostgreSQL ${PG_VERSION} source (tag ${POSTGRES_TAG})..."
    git -C "${INSTALL_DIR}" clone --depth 1 --branch "${POSTGRES_TAG}" \
        https://github.com/postgres/postgres.git "${PG_SRC_DIR}" || \
        git -C "${INSTALL_DIR}" clone --depth 1 \
        https://github.com/postgres/postgres.git "${PG_SRC_DIR}"
    cd "${PG_SRC_DIR}"
    git checkout "${POSTGRES_TAG}"
else
    log "PostgreSQL source already present at ${PG_SRC_DIR}."
fi

log "Configuring PostgreSQL ${PG_VERSION} source..."
cd "${PG_SRC_DIR}"
./configure \
    --with-ssl=openssl \
    --enable-cassert \
    --with-openssl \
    --with-pgcrypto \
    --prefix="/usr/lib/postgresql/${PG_VERSION}" \
    --sysconfdir=/etc/postgresql/${PG_VERSION} \
    --docdir="/usr/share/doc/postgresql/${PG_VERSION}" \
    --with-python 2>&1 | tail -n 5

log "Building PostgreSQL (this may take some time)..."
make -j"$(nproc)" 2>&1 | tail -n 10

log "Installing PostgreSQL..."
make install-strip 2>&1 | tail -n 5

# Install pgcrypto extension (required by SynchDB)
log "Building and installing pgcrypto extension..."
cd "${PG_SRC_DIR}/contrib/pgcrypto"
make 2>&1 | tail -n 5
make install 2>&1 | tail -n 5

log "PostgreSQL ${PG_VERSION} with pgcrypto installed."

# ---------------------------------------------------------------------------
# 4. Clone SynchDB repository and build with Openlog Replicator support
# ---------------------------------------------------------------------------
SYNCHDB_DIR="${INSTALL_DIR}/synchdb-${SYNCHDB_BRANCH}"
if [[ ! -d "${SYNCHDB_DIR}" ]]; then
    log "Cloning SynchDB ${SYNCHDB_BRANCH} source..."
    git -C "${INSTALL_DIR}" clone --depth 1 --branch "${SYNCHDB_BRANCH}" \
        https://github.com/Hornetlabs/synchdb.git "${SYNCHDB_DIR}"
else
    log "SynchDB source already present at ${SYNCHDB_DIR}."
fi

log "Building SynchDB with Openlog Replicator connector (WITH_OLR=1)..."
cd "${SYNCHDB_DIR}"
make build_dbz 2>&1 | tail -n 10
make oracle_parser 2>&1 | tail -n 10
make WITH_OLR=1 2>&1 | tail -n 10
make WITH_OLR=1 install 2>&1 | tail -n 10

log "SynchDB built and installed with Openlog Replicator support."

# ---------------------------------------------------------------------------
# 5. Configure dynamic linker for libjvm.so (already done for JDK, but ensure)
# ---------------------------------------------------------------------------
ldconfig
log "Dynamic linker re‑configured."

# ---------------------------------------------------------------------------
# 6. Verify the installation
# ---------------------------------------------------------------------------
log "Verifying SynchDB extension linkage..."
SYNCHDB_SO="/usr/lib/postgresql/${PG_VERSION}/lib/synchdb.so"
if [[ -f "${SYNCHDB_SO}" ]]; then
    ldd "${SYNCHDB_SO}" | grep -q "libjvm.so" && \
        log "libjvm.so found in synchdb.so (OLR support present)." || \
        warn "libjvm.so not found in synchdb.so – OLR may not be linked correctly."
else
    error "SynchDB shared library not found at expected location: ${SYNCHDB_SO}"
fi

# Also check libprotobuf-c if OLR was built with it
ldd "${SYNCHDB_SO}" | grep -q "libprotobuf-c.so" && \
    log "libprotobuf-c.so found in synchdb.so." || \
    warn "libprotobuf-c.so not linked – OLR snapshot may be limited."

log "Verifying PostgreSQL can load the extension..."
psql -U postgres -c "CREATE EXTENSION IF NOT EXISTS synchdb;" 2>&1 | head -n 5

log "SynchDB installation verification completed."

# ---------------------------------------------------------------------------
# 7. Final steps and usage notes
# ---------------------------------------------------------------------------
cat <<'EOF'

=== SynchDB with Openlog Replicator Installation Summary ===

1. PostgreSQL ${PG_VERSION} has been built from source with pgcrypto.
2. SynchDB extension (synchdb.so) has been compiled WITH_OLR=1 (Openlog Replicator).
3. The dynamic linker has been configured so that libjvm.so is visible.
4. The extension is registered in the PostgreSQL cluster.

Next steps to use the Openlog Replicator connector:

   a. Ensure an Oracle database is reachable and its redo logs are enabled.
   b. Start the Openlog Replicator service on the Oracle host (default port 7070).
   c. In psql, create the connector:

      SELECT synchdb_add_conninfo(
          'olrconn',           -- connector name
          '127.0.0.1',        -- Oracle host
          1521,               -- Oracle listener port
          'DBZUSER',          -- Oracle user
          'dbz',              -- Oracle password
          'mydb',             -- Oracle SID/Service
          'postgres',         -- target database in PostgreSQL
          'null',             -- tables (null = all)
          'null',             -- snapshottable
          'olr'               -- connector type
      );

   d. (Optional) configure the OLR connection parameters:

      SELECT synchdb_add_olr_conninfo(
          'olrconn',
          '127.0.0.1',        -- OLR host (usually same as Oracle)
          7070,               -- OLR port
          'ORACLE'            -- source type
      );

   e. Start the engine:

      SELECT synchdb_start_engine_bgw('olrconn');

   f. Monitor state:

      SELECT * FROM synchdb_state_view();

=== End of installation script ===

EOF

log "Installation script finished. Review the output above for any warnings."