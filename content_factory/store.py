"""Persistance des Métadonnées : jamais de média binaire (règle AGENTS.md)."""

import json
import re
import threading
import uuid
from typing import Any, Mapping, Protocol, Sequence

from .errors import ConflictError, DependencyMissing, InvalidRequest

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


class MetadataStore(Protocol):
    """Stockage de lignes de métadonnées (tables logiques)."""

    def insert(self, table: str, row: Mapping[str, Any]) -> None: ...
    def get(self, table: str, row_id: str) -> dict[str, Any] | None: ...
    def list(self, table: str, **filters: Any) -> list[dict[str, Any]]: ...
    def update(self, table: str, row_id: str, values: Mapping[str, Any]) -> None: ...

    def insert_if_absent(self, table: str, row: Mapping[str, Any]) -> bool:
        """Insère la ligne ; ``False`` si elle existe déjà (rien n'est écrit)."""
        ...

    def update_if(self, table: str, row_id: str, *, expected: Mapping[str, Any],
                  values: Mapping[str, Any],
                  inserts: Sequence[tuple[str, Mapping[str, Any]]] = ()) -> bool:
        """Met à jour la ligne si elle porte encore les valeurs ``expected``.

        La vérification, les insertions ``inserts`` (table, ligne) et la mise à
        jour forment une seule opération atomique : tout est écrit, ou rien.
        ``False`` : la ligne a changé ou n'existe pas, rien n'est écrit. Une
        ligne de ``inserts`` déjà présente lève :class:`ConflictError`.
        """
        ...


def assert_metadata_only(values: Mapping[str, Any]) -> None:
    """Refuse toute valeur binaire : la base ne contient que des métadonnées."""
    for name, value in values.items():
        if isinstance(value, (bytes, bytearray, memoryview)):
            raise InvalidRequest(f"média binaire interdit en base : colonne {name}")
        try:
            json.dumps(value)
        except (TypeError, ValueError) as exc:
            raise InvalidRequest(f"métadonnée non sérialisable : colonne {name}") from exc


def _ident(value: str) -> str:
    """Valide un identifiant SQL (table ou colonne) : aucune injection possible."""
    if not _IDENT.match(value):
        raise InvalidRequest(f"identifiant SQL invalide : {value!r}")
    return value


class MemoryMetadataStore:
    """Implémentation en mémoire (tests, POC sans PostgreSQL)."""

    def __init__(self) -> None:
        self._tables: dict[str, dict[str, dict[str, Any]]] = {}
        # Rend atomiques les écritures entre fils d'exécution d'un même processus.
        self._lock = threading.RLock()

    def insert(self, table: str, row: Mapping[str, Any]) -> None:
        assert_metadata_only(row)
        with self._lock:
            self._tables.setdefault(table, {})[str(row["id"])] = dict(row)

    def get(self, table: str, row_id: str) -> dict[str, Any] | None:
        row = self._tables.get(table, {}).get(str(row_id))
        return dict(row) if row is not None else None

    def list(self, table: str, **filters: Any) -> list[dict[str, Any]]:
        with self._lock:
            rows = list(self._tables.get(table, {}).values())
        return sorted((dict(row) for row in rows
                      if all(row.get(name) == value for name, value in filters.items())),
                      key=lambda row: str(row.get("id", "")))

    def update(self, table: str, row_id: str, values: Mapping[str, Any]) -> None:
        assert_metadata_only(values)
        with self._lock:
            rows = self._tables.setdefault(table, {})
            if str(row_id) not in rows:
                raise InvalidRequest(f"ligne inconnue : {table}/{row_id}")
            rows[str(row_id)].update(values)

    def insert_if_absent(self, table: str, row: Mapping[str, Any]) -> bool:
        assert_metadata_only(row)
        with self._lock:
            rows = self._tables.setdefault(table, {})
            if str(row["id"]) in rows:
                return False
            rows[str(row["id"])] = dict(row)
            return True

    def update_if(self, table: str, row_id: str, *, expected: Mapping[str, Any],
                  values: Mapping[str, Any],
                  inserts: Sequence[tuple[str, Mapping[str, Any]]] = ()) -> bool:
        for contenu in (values, *(row for _, row in inserts)):
            assert_metadata_only(contenu)
        with self._lock:
            courant = self._tables.get(table, {}).get(str(row_id))
            if courant is None or any(courant.get(name) != value
                                      for name, value in expected.items()):
                return False
            # Tout est vérifié avant la première écriture : tout ou rien.
            cles = [(cible, str(row["id"])) for cible, row in inserts]
            if len(set(cles)) != len(cles) or any(cle in self._tables.get(cible, {})
                                                  for cible, cle in cles):
                raise ConflictError(f"ligne déjà présente, écriture annulée : {table}/{row_id}")
            for cible, row in inserts:
                self._tables.setdefault(cible, {})[str(row["id"])] = dict(row)
            courant.update(values)
            return True


class PostgresMetadataStore:
    """Implémentation PostgreSQL (psycopg 3) des métadonnées."""

    def __init__(self, dsn: str) -> None:
        try:
            import psycopg
            from psycopg.types.json import Jsonb
        except ImportError as exc:
            raise DependencyMissing("psycopg (v3) est requis pour PostgreSQL") from exc
        self._psycopg, self._jsonb, self._dsn = psycopg, Jsonb, dsn

    def _adapt(self, value: Any) -> Any:
        return self._jsonb(value) if isinstance(value, (dict, list)) else value

    @staticmethod
    def _valeur(value: Any) -> Any:
        """Une colonne ``uuid`` revient en texte, comme dans le magasin mémoire."""
        return str(value) if isinstance(value, uuid.UUID) else value

    def _executer(self, cur: Any, table: str, statement: str,
                  params: list[Any]) -> list[dict[str, Any]]:
        cur.execute(statement.format(table=_ident(table)), params)
        if cur.description is None:  # écriture sans RETURNING : aucun résultat à lire
            return []
        names = [column.name for column in cur.description]
        return [dict(zip(names, map(self._valeur, row))) for row in cur.fetchall()]

    def _sql(self, table: str, statement: str, params: list[Any]) -> list[dict[str, Any]]:
        with self._psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            return self._executer(cur, table, statement, params)

    def _insertion(self, row: Mapping[str, Any]) -> tuple[str, list[Any]]:
        assert_metadata_only(row)
        columns = [_ident(name) for name in row]
        return (f"INSERT INTO {{table}} ({', '.join(columns)}) VALUES "
                f"({', '.join(['%s'] * len(columns))})",
                [self._adapt(row[name]) for name in columns])

    def _mise_a_jour(self, row_id: str, values: Mapping[str, Any]) -> tuple[str, list[Any]]:
        assert_metadata_only(values)
        columns = [_ident(name) for name in values]
        return (f"UPDATE {{table}} SET {', '.join(f'{c} = %s' for c in columns)} WHERE id = %s",
                [self._adapt(values[name]) for name in columns] + [row_id])

    def insert(self, table: str, row: Mapping[str, Any]) -> None:
        self._sql(table, *self._insertion(row))

    def get(self, table: str, row_id: str) -> dict[str, Any] | None:
        rows = self._sql(table, "SELECT * FROM {table} WHERE id = %s", [row_id])
        return rows[0] if rows else None

    def list(self, table: str, **filters: Any) -> list[dict[str, Any]]:
        clauses = [f"{_ident(name)} = %s" for name in filters]
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self._sql(table, f"SELECT * FROM {{table}}{where} ORDER BY id",
                         [self._adapt(value) for value in filters.values()])

    def update(self, table: str, row_id: str, values: Mapping[str, Any]) -> None:
        self._sql(table, *self._mise_a_jour(row_id, values))

    def insert_if_absent(self, table: str, row: Mapping[str, Any]) -> bool:
        statement, params = self._insertion(row)
        return bool(self._sql(table, statement + " ON CONFLICT DO NOTHING RETURNING id", params))

    def update_if(self, table: str, row_id: str, *, expected: Mapping[str, Any],
                  values: Mapping[str, Any],
                  inserts: Sequence[tuple[str, Mapping[str, Any]]] = ()) -> bool:
        clauses = "".join(f" AND {_ident(name)} = %s" for name in expected)
        # Le bloc `connect` valide la transaction en sortie et l'annule sur exception.
        try:
            with self._psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
                # Le verrou de ligne tient jusqu'à la fin de la transaction.
                if not self._executer(cur, table,
                                      f"SELECT id FROM {{table}} WHERE id = %s{clauses} FOR UPDATE",
                                      [row_id, *(self._adapt(v) for v in expected.values())]):
                    return False
                for cible, row in inserts:
                    self._executer(cur, cible, *self._insertion(row))
                self._executer(cur, table, *self._mise_a_jour(row_id, values))
                return True
        except self._psycopg.errors.UniqueViolation as exc:
            raise ConflictError(
                f"ligne déjà présente, écriture annulée : {table}/{row_id}") from exc
