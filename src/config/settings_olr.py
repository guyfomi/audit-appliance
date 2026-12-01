"""
Extension des Settings pour OpenLogReplicator.
Ces champs sont ajoutés à la classe Settings principale.

Usage dans config/settings.py — ajouter ces champs à la classe Settings :

    # ── OpenLogReplicator ─────────────────────────────────────────────────────
    olr_mode:                str  = "network"   # "network" | "file"
    olr_host:                str  = "127.0.0.1"
    olr_port:                int  = 9000
    olr_output_dir:          str  = "/var/olr/output"
    olr_database_name:       str  = ""          # défaut : oracle_service
    olr_checkpoint_file:     str  = "/var/lib/audit-appliance/checkpoints/olr.checkpoint"
    olr_poll_interval_ms:    int  = 200
    olr_reconnect_delay_s:   int  = 5
    olr_file_pattern:        str  = "*.json"

Ce module documente uniquement les variables — les ajouter à settings.py manuellement.
"""

OLR_ENV_VARS = {
    # Variable d'environnement → valeur par défaut → description
    "CDC_ADAPTER":           ("openlogreplicator",  "Type d'adapter CDC : openlogreplicator | synchdb | mock"),
    "OLR_MODE":              ("network",            "Mode OLR : network (socket TCP) | file (fichiers JSON)"),
    "OLR_HOST":              ("127.0.0.1",          "Adresse d'écoute du serveur TCP (mode network)"),
    "OLR_PORT":              ("9000",               "Port d'écoute du serveur TCP (mode network)"),
    "OLR_OUTPUT_DIR":        ("/var/olr/output",    "Répertoire de sortie OLR (mode file)"),
    "OLR_DATABASE_NAME":     ("",                   "Nom de la base Oracle (défaut : ORACLE_SERVICE)"),
    "OLR_CHECKPOINT_FILE":   ("/var/lib/audit-appliance/checkpoints/olr.checkpoint",
                                                    "Fichier de checkpoint local OLR"),
    "OLR_POLL_INTERVAL_MS":  ("200",                "Intervalle de polling en mode file (ms)"),
    "OLR_RECONNECT_DELAY_S": ("5",                  "Délai de reconnexion en mode network (s)"),
    "OLR_FILE_PATTERN":      ("*.json",             "Pattern de fichiers à surveiller (mode file)"),
}
