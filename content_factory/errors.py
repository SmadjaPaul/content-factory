"""Erreurs du domaine Content Factory.

Toutes les erreurs métier héritent de :class:`ContentFactoryError` : la couche
API (HTTP, MCP, CLI) n'a ainsi qu'un seul type à traiter. Le message est
destiné à l'appelant, pas de trace technique.
"""


class ContentFactoryError(Exception):
    """Erreur métier de base (message destiné à l'appelant)."""


class InvalidRequest(ContentFactoryError):
    """Requête mal formée ou état incompatible."""


class NotFound(ContentFactoryError):
    """Ressource inexistante ou invisible pour l'appelant."""


class InvalidEntity(ContentFactoryError):
    """Entité ou champ non conforme au contrat."""


class SchemaValidationError(ContentFactoryError):
    """Payload non conforme au schéma versionné."""


class TransitionError(ContentFactoryError):
    """Transition de cycle de vie interdite."""


class PermissionDenied(ContentFactoryError):
    """Le rôle de l'acteur ne permet pas l'opération demandée."""


class ConflictError(ContentFactoryError):
    """Conflit d'idempotence ou de version concurrente."""


class UnknownCommandError(ContentFactoryError):
    """Commande inconnue du catalogue."""


class IntegrityError(ContentFactoryError):
    """Le contenu reçu ne correspond pas au condensat déclaré."""


class ImportNotAuthorized(ContentFactoryError):
    """Import Immich sans sélection explicite ni confirmation humaine."""


class DependencyMissing(ContentFactoryError):
    """Dépendance optionnelle absente de l'environnement d'exécution."""
