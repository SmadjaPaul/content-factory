"""Erreurs du domaine Content Factory.

Toutes les erreurs métier héritent de :class:`ContentFactoryError` : la couche
API (HTTP, MCP, CLI) n'a ainsi qu'un seul type à traiter.
"""


class ContentFactoryError(Exception):
    """Erreur métier de base."""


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
