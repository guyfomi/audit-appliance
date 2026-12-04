"""Exceptions spécifiques aux adaptateurs CDC."""


class CDCError(Exception):
    """Erreur générique CDC."""

class CDCConnectionError(CDCError):
    """Impossible de se connecter à la source CDC."""

class CDCPositionError(CDCError):
    """La position CDC (SCN) demandée n'est plus disponible."""

class CDCAuthError(CDCError):
    """Erreur d'authentification vers la source CDC."""
