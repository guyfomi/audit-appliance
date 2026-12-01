# OpenLogReplicator — Intégration avec l'appliance

## Qu'est-ce qu'OpenLogReplicator ?

OpenLogReplicator (OLR) est un connecteur CDC open-source écrit en C++
qui lit directement les REDO logs Oracle sans passer par LogMiner.
Il est plus léger, plus rapide et nécessite moins de droits Oracle que LogMiner.

**Projet :** https://github.com/bersler/OpenLogReplicator

```
Oracle REDO / Archived logs
        │
        ▼  lecture directe (sans LogMiner)
OpenLogReplicator (C++ daemon)
        │
        ├── Mode Kafka (avec topic JSON)
        ├── Mode Network (Protobuf sur socket TCP)
        └── Mode File (fichiers JSON locaux)  ← mode utilisé ici
        │
        ▼
OLR CDC Adapter (CDCAdapter Python)
        │
        ▼
Audit Engine
```

**Avantages par rapport à SynchDB / LogMiner :**
- Lecture directe des fichiers REDO — pas d'appel à DBMS_LOGMNR
- Moins de droits Oracle requis
- Performances supérieures (C++ natif)
- Zéro dépendance à Java
- Open-source (GPLv3)
- Supporte Oracle 11g R2, 12c, 18c, 19c, 21c

**Contrainte :** OLR doit avoir accès aux fichiers REDO/archive logs d'Oracle,
soit sur le même serveur que la base Oracle, soit via montage NFS/SFTP.

---

## 1. Architecture de l'intégration

```
┌─────────────────────────────────────────────────────┐
│  VM Oracle DB                                       │
│  /u01/oradata/COREBANK/redo*.log                    │
│  /u01/fast_recovery_area/COREBANK/archive/*.arc     │
└──────────────────┬──────────────────────────────────┘
                   │ NFS mount (si OLR sur VM séparée)
                   │ ou accès local (si OLR sur même VM)
┌──────────────────▼──────────────────────────────────┐
│  OpenLogReplicator daemon                           │
│  Lit les REDO logs en C++                          │
│  Écrit les événements en JSON → /var/olr/output/   │
└──────────────────┬──────────────────────────────────┘
                   │ inotify / polling JSON files
┌──────────────────▼──────────────────────────────────┐
│  OLR CDC Adapter (Python — src/cdc/olr/)            │
│  Implémente CDCAdapter                              │
│  Traduit OLR JSON → CDCEvent normalisé              │
└──────────────────┬──────────────────────────────────┘
                   │ CDCEvent
┌──────────────────▼──────────────────────────────────┐
│  Audit Engine (inchangé)                            │
└─────────────────────────────────────────────────────┘
```

**Mode réseau (alternative) :** OLR peut envoyer les événements via
un socket TCP en Protobuf. L'adaptateur `OLRNetworkAdapter` gère ce mode.

---

## 2. Prérequis Oracle

OLR nécessite moins de droits que LogMiner :

```sql
-- Utilisateur minimal pour OLR
CREATE USER olr_user IDENTIFIED BY "MotDePasseFort123!";
GRANT CREATE SESSION TO olr_user;
GRANT SELECT ON V_$DATABASE TO olr_user;
GRANT SELECT ON V_$LOG TO olr_user;
GRANT SELECT ON V_$LOGFILE TO olr_user;
GRANT SELECT ON V_$ARCHIVED_LOG TO olr_user;
GRANT SELECT ON V_$INSTANCE TO olr_user;

-- Supplemental logging (obligatoire)
ALTER DATABASE ADD SUPPLEMENTAL LOG DATA;

-- Par table (pour BEFORE/AFTER complets)
ALTER TABLE BANK.CUSTOMER    ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS;
ALTER TABLE BANK.ACCOUNT     ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS;
ALTER TABLE BANK.LOAN        ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS;
ALTER TABLE BANK.TRANSACTION ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS;

-- Vérifier
SELECT SUPPLEMENTAL_LOG_DATA_MIN FROM V$DATABASE;
-- → YES
```

**Accès aux fichiers REDO :** OLR doit lire les fichiers REDO directement.
L'utilisateur système qui lance OLR doit avoir accès en lecture aux fichiers :

```bash
# Sur le serveur Oracle
ls -la /u01/oradata/COREBANK/
ls -la /u01/fast_recovery_area/COREBANK/archivelog/

# Si OLR tourne sur la même VM que Oracle :
useradd olr
usermod -a -G oinstall olr   # groupe Oracle pour accès aux REDO

# Si OLR tourne sur une VM séparée :
# Monter les REDO via NFS (voir section 5)
```

---

## 3. Installation de OpenLogReplicator

```bash
sudo bash /opt/audit-appliance/olr/install/install-olr.sh
```

### Installation manuelle (si le script échoue)

```bash
# Dépendances
sudo apt-get install -y \
    build-essential cmake git \
    libprotobuf-dev protobuf-compiler \
    librdkafka-dev \
    rapidjson-dev \
    libaio-dev

# Cloner et compiler
cd /opt
sudo git clone https://github.com/bersler/OpenLogReplicator.git
cd OpenLogReplicator
sudo mkdir build && cd build
sudo cmake .. \
    -DWITH_PROTOBUF=1 \
    -DWITH_RDKAFKA=0 \
    -DCMAKE_BUILD_TYPE=Release
sudo make -j$(nproc)
sudo make install

# Vérifier
OpenLogReplicator --version
```

---

## 4. Configuration OpenLogReplicator

### Fichier de configuration principal

Le fichier `/opt/olr/config/OpenLogReplicator.json` contrôle le comportement d'OLR.

**Mode fichier JSON (recommandé pour l'intégration)** :

```json
{
  "version": "1.4.0",
  "dump-log-columns": 0,
  "log-level": 2,
  "sources": [
    {
      "alias": "COREBANK",
      "type": "ORACLE",
      "memory-min-mb": 256,
      "memory-max-mb": 1024,
      "read-redo-log": 1,
      "con-string": "//oracle-host:1521/COREBANK",
      "user": "olr_user",
      "password": "MotDePasseFort123!",
      "start-scn": 0,
      "suppress-redundant-columns": 1,
      "filter": {
        "table": [
          {"owner": "BANK", "table": "CUSTOMER"},
          {"owner": "BANK", "table": "ACCOUNT"},
          {"owner": "BANK", "table": "LOAN"},
          {"owner": "BANK", "table": "TRANSACTION"},
          {"owner": "BANK", "table": "COLLATERAL"}
        ]
      }
    }
  ],
  "targets": [
    {
      "alias": "audit-output",
      "type": "NETWORK",
      "host": "127.0.0.1",
      "port": 9000,
      "timestamp": "iso8601",
      "char": "hex",
      "message": "json",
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
        "unknown-type": 1
      }
    }
  ]
}
```

**Mode fichier JSON (alternatif — plus simple, sans socket)** :

```json
{
  "targets": [
    {
      "alias": "audit-files",
      "type": "FILE",
      "path": "/var/olr/output",
      "file-size-mb": 50,
      "new-line": 1,
      "format": {
        "type": "json",
        "scn": 1,
        "op": 1,
        "columns": 1,
        "op-type": "text"
      }
    }
  ]
}
```

---

## 5. Accès NFS aux REDO logs (VM séparée)

Si OLR tourne sur la VM appliance et Oracle sur un serveur dédié :

```bash
# Sur le serveur Oracle — exporter les REDO logs
sudo apt-get install -y nfs-kernel-server  # ou yum install nfs-utils

# /etc/exports (serveur Oracle)
/u01/oradata/COREBANK    10.10.1.50(ro,sync,no_subtree_check)
/u01/fast_recovery_area  10.10.1.50(ro,sync,no_subtree_check)

sudo exportfs -ra
sudo systemctl restart nfs-kernel-server

# Sur la VM appliance — monter les REDO
sudo mkdir -p /mnt/oracle-redo/online /mnt/oracle-redo/archive
sudo mount oracle-host:/u01/oradata/COREBANK    /mnt/oracle-redo/online
sudo mount oracle-host:/u01/fast_recovery_area  /mnt/oracle-redo/archive

# Rendre le montage permanent (/etc/fstab)
echo "oracle-host:/u01/oradata/COREBANK    /mnt/oracle-redo/online  nfs  ro,_netdev  0  0" | sudo tee -a /etc/fstab
echo "oracle-host:/u01/fast_recovery_area  /mnt/oracle-redo/archive nfs  ro,_netdev  0  0" | sudo tee -a /etc/fstab

# Dans OpenLogReplicator.json — spécifier les chemins locaux
# "redo-log-path": "/mnt/oracle-redo/online",
# "archive-log-path": "/mnt/oracle-redo/archive"
```

---

## 6. Configuration de l'appliance pour OLR

Dans `/opt/audit-appliance/config/appliance.env` :

```bash
# Remplacer synchdb par openlogreplicator
CDC_ADAPTER=openlogreplicator

# Mode réseau (OLR envoie sur socket TCP)
OLR_MODE=network
OLR_HOST=127.0.0.1
OLR_PORT=9000

# Mode fichier (OLR écrit des fichiers JSON)
# OLR_MODE=file
# OLR_OUTPUT_DIR=/var/olr/output
# OLR_POLL_INTERVAL_MS=500

# Paramètres communs
OLR_DATABASE_NAME=COREBANK
OLR_CHECKPOINT_FILE=/var/lib/audit-appliance/checkpoints/olr.checkpoint
```

Redémarrer le CDC :

```bash
sudo systemctl restart audit-cdc
journalctl -u audit-cdc -f
```

---

## 7. Format JSON d'OpenLogReplicator

OLR produit des messages JSON avec ce format :

```json
{
  "scn": 123456789,
  "tm": "2026-11-20T15:32:18.342000Z",
  "xid": "8.23.918273",
  "op": "U",
  "schema": "BANK",
  "table": "CUSTOMER",
  "before": {
    "CREDIT_LIMIT": {"value": 5000000, "type": "NUMBER"},
    "STATUS":       {"value": "ACTIVE", "type": "VARCHAR2"}
  },
  "after": {
    "CREDIT_LIMIT": {"value": 8000000, "type": "NUMBER"},
    "STATUS":       {"value": "ACTIVE", "type": "VARCHAR2"}
  }
}
```

**Mapping des opérations OLR → CDCEvent :**

| OLR `op` | CDCEvent `operation` |
|---------|---------------------|
| `I`     | INSERT |
| `U`     | UPDATE |
| `D`     | DELETE |
| `T`     | TRUNCATE |
| `DDL`   | DDL |

---

## 8. Résolution des problèmes

### OLR ne trouve pas les REDO logs

```bash
# Vérifier les chemins dans la config OLR
journalctl -u openlogreplicator -f

# Vérifier l'accès aux fichiers
ls -la /u01/oradata/COREBANK/*.log
ls -la /mnt/oracle-redo/online/  # si NFS

# Tester avec strace
strace -e openat OpenLogReplicator --config /opt/olr/config/OpenLogReplicator.json 2>&1 | grep redo
```

### SCN trop ancien

```bash
# OLR démarre depuis le SCN courant si le checkpoint est trop vieux
# Réinitialiser :
sudo systemctl stop openlogreplicator audit-cdc

# Supprimer le checkpoint OLR
rm -f /opt/olr/checkpoint/*.json

# Réinitialiser le checkpoint de l'appliance
sudo -u audit psql -d audit -c "
    UPDATE cdc_checkpoint SET last_scn = NULL WHERE database_id = 1;
"
rm -f /var/lib/audit-appliance/checkpoints/olr.checkpoint

sudo systemctl start openlogreplicator
sleep 5
sudo systemctl start audit-cdc
```

### Connexion refusée (mode réseau)

```bash
# Vérifier qu'OLR écoute sur le port configuré
ss -tlnp | grep 9000
netstat -tlnp | grep 9000

# Vérifier la config réseau dans OpenLogReplicator.json
cat /opt/olr/config/OpenLogReplicator.json | python3 -m json.tool | grep -A5 '"type": "NETWORK"'
```
