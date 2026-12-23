"""État du bus de commandes dans SQLite (bibliothèque standard).

Entités, audit, refus et clés d'idempotence survivent à un redémarrage, et
plusieurs processus (serveur MCP, serveur web) partagent la même base : rien
n'est gardé en mémoire, chaque lecture relit la base, et chaque commande
s'exécute dans une transaction ``BEGIN IMMEDIATE`` qui sérialise les écritures.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

from .commands import CommandBus, CommandResult, Handler
from .entities import AuditLog, Store, make_entity, new_id, utcnow_iso
from .errors import InvalidEntity
from .identity import Principal

_TABLES = """
create table if not exists entites (
    kind text not null, id text not null, revision integer not null, donnees text not null,
    primary key (kind, id));
create table if not exists audit (journal text not null, donnees text not null);
create table if not exists idempotence (
    workspace_id text not null, cle text not null, empreinte text not null, resultat text not null,
    primary key (workspace_id, cle));
create table if not exists demandes (
    workspace_id text not null, cle text not null, empreinte text not null, resultat text not null,
    primary key (workspace_id, cle));
"""


def _json(valeur: Any) -> str:
    return json.dumps(valeur, ensure_ascii=False, allow_nan=False)


def creer_prive(chemin: Path | str) -> None:
    """Crée le fichier s'il manque, lisible et modifiable par son seul propriétaire.

    Un fichier existant n'est jamais ouvert : fermer un descripteur d'une base SQLite
    libère les verrous POSIX de tout le processus, et la base peut se corrompre.
    """
    try:
        os.close(os.open(chemin, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass
    os.chmod(chemin, 0o600)


class Base:
    """Une connexion SQLite, partagée par les fils d'un processus sous verrou."""

    def __init__(self, chemin: Path) -> None:
        chemin.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # SQLite donne aux fichiers WAL les droits de la base.
        creer_prive(chemin)
        creer_prive(f"{chemin}.init")
        self._verrou = threading.RLock()
        self._profondeur = 0
        self._connexion = sqlite3.connect(chemin, timeout=60, isolation_level=None, check_same_thread=False)
        # Le passage en WAL n'attend pas : deux ouvertures simultanées sont sérialisées ici.
        with open(f"{chemin}.init", "a") as verrou:
            fcntl.flock(verrou, fcntl.LOCK_EX)
            self._connexion.execute("pragma journal_mode=wal")
            self._connexion.executescript(_TABLES)
        # Ceux qui existaient déjà avec d'autres droits : par le chemin, sans les ouvrir.
        for annexe in (f"{chemin}-wal", f"{chemin}-shm"):
            try:
                os.chmod(annexe, 0o600)
            except FileNotFoundError:
                pass

    def lire(self, requete: str, *valeurs: Any) -> list[tuple]:
        with self._verrou:
            return self._connexion.execute(requete, valeurs).fetchall()

    ecrire = lire

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Tout ou rien. Imbriquée, elle devient un point de reprise (``savepoint``)."""
        with self._verrou:
            niveau = self._profondeur
            debut, fin, annuler = (
                ("begin immediate", "commit", ["rollback"]) if niveau == 0 else
                (f"savepoint s{niveau}", f"release s{niveau}", [f"rollback to s{niveau}", f"release s{niveau}"]))
            self._connexion.execute(debut)
            self._profondeur += 1
            try:
                yield
                self._connexion.execute(fin)
            except BaseException:
                # Disque plein : SQLite a parfois déjà tout annulé. Annuler à nouveau
                # lèverait « no transaction is active » à la place de la vraie erreur.
                if self._connexion.in_transaction:
                    for instruction in annuler:
                        self._connexion.execute(instruction)
                raise
            finally:
                self._profondeur -= 1

    def fermer(self) -> None:
        self._connexion.close()


class StoreSqlite(Store):
    """:class:`~content_factory.entities.Store` écrit dans la table ``entites``."""

    def __init__(self, base: Base) -> None:
        self.base = base

    def put(self, kind: str, entity: Mapping[str, Any]) -> None:
        self.base.ecrire(
            "insert into entites values (?, ?, 1, ?) on conflict (kind, id) "
            "do update set revision = revision + 1, donnees = excluded.donnees",
            kind, entity["id"], _json(entity))

    def append(self, kind: str, entity: Mapping[str, Any]) -> None:
        try:
            self.base.ecrire("insert into entites values (?, ?, 1, ?)", kind, entity["id"], _json(entity))
        except sqlite3.IntegrityError:
            raise InvalidEntity(f"{kind} {entity['id']} existe déjà : dépôt immuable refusé") from None

    def get(self, kind: str, entity_id: str) -> Optional[dict[str, Any]]:
        lignes = self.base.lire("select donnees from entites where kind = ? and id = ?", kind, entity_id)
        return json.loads(lignes[0][0]) if lignes else None

    def version_of(self, kind: str, entity_id: str) -> Optional[int]:
        lignes = self.base.lire("select revision, donnees from entites where kind = ? and id = ?", kind, entity_id)
        if not lignes:
            return None
        return json.loads(lignes[0][1])["version"] if kind == "EditVersion" else lignes[0][0]

    def remove(self, kind: str, entity_id: str) -> bool:
        with self.base.transaction():
            existait = self.get(kind, entity_id) is not None
            self.base.ecrire("delete from entites where kind = ? and id = ?", kind, entity_id)
        return existait

    def all(self, kind: str) -> list[dict[str, Any]]:
        # Ordre de création : une mise à jour garde sa place, comme le dictionnaire en mémoire.
        return [json.loads(ligne[0]) for ligne in
                self.base.lire("select donnees from entites where kind = ? order by rowid", kind)]


class AuditSqlite(AuditLog):
    """Journal append-only ; ``journal`` sépare l'audit des refus faits à des tiers."""

    def __init__(self, base: Base, journal: str = "audit") -> None:
        self.base, self.journal = base, journal

    @property
    def events(self) -> list[dict[str, Any]]:
        return [json.loads(ligne[0]) for ligne in
                self.base.lire("select donnees from audit where journal = ? order by rowid", self.journal)]

    def append(self, **champs: Any) -> dict[str, Any]:
        champs.setdefault("at", utcnow_iso())
        evenement = make_entity("AuditEvent", id=new_id("AuditEvent"), **champs)
        self.restaurer(evenement)
        return evenement

    def trouver(self, audit_id: str) -> Optional[dict[str, Any]]:
        lignes = self.base.lire("select donnees from audit where journal = ? and json_extract(donnees, '$.id') = ?",
                                self.journal, audit_id)
        return json.loads(lignes[0][0]) if lignes else None

    def restaurer(self, evenement: Mapping[str, Any]) -> None:
        self.base.ecrire("insert into audit values (?, ?)", self.journal, _json(evenement))


class _Idempotence:
    """Le dictionnaire ``CommandBus._idempotency``, écrit en base."""

    def __init__(self, base: Base) -> None:
        self.base = base

    def get(self, portee: tuple[str, str]) -> Optional[tuple[str, CommandResult]]:
        lignes = self.base.lire("select empreinte, resultat from idempotence where workspace_id = ? and cle = ?", *portee)
        return (lignes[0][0], CommandResult(**json.loads(lignes[0][1]))) if lignes else None

    def __setitem__(self, portee: tuple[str, str], valeur: tuple[str, CommandResult]) -> None:
        self.base.ecrire("insert into idempotence values (?, ?, ?, ?)", *portee, valeur[0], _json(asdict(valeur[1])))


class BusPersistant(CommandBus):
    """:class:`~content_factory.commands.CommandBus` dont l'état vit dans SQLite."""

    def __init__(self, chemin: Path, **options: Any) -> None:
        self.base = Base(Path(chemin))
        super().__init__(state=StoreSqlite(self.base), audit=AuditSqlite(self.base), **options)
        self.denied = AuditSqlite(self.base, "refus")
        self._idempotency = _Idempotence(self.base)

    def register(self, kind: str, handler: Handler) -> None:
        def protege(bus: CommandBus, enveloppe: Mapping[str, Any], role: str) -> Mapping[str, Any]:
            # Un gestionnaire qui échoue en route ne laisse aucune écriture partielle.
            with self.base.transaction():
                return handler(bus, enveloppe, role)

        super().register(kind, protege)

    def execute(self, enveloppe: Mapping[str, Any], *, principal: Principal) -> CommandResult:
        with self.base.transaction():
            return super().execute(enveloppe, principal=principal)
