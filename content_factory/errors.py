"""Erreurs métier attendues par l'appelant."""


class ContentFactoryError(Exception):
    """Erreur métier (message destiné à l'appelant, pas de trace technique)."""


class InvalidRequest(ContentFactoryError):
    """Requête mal formée ou état incompatible."""


class NotFound(ContentFactoryError):
    """Ressource inexistante ou invisible pour l'appelant."""


class PermissionDenied(ContentFactoryError):
    """L'appelant n'a pas les droits requis sur la ressource."""


class IntegrityError(ContentFactoryError):
    """Le contenu reçu ne correspond pas au condensat déclaré."""


class ImportNotAuthorized(ContentFactoryError):
    """Import Immich sans sélection explicite ni confirmation humaine."""


class DependencyMissing(ContentFactoryError):
    """Dépendance optionnelle absente de l'environnement d'exécution."""
