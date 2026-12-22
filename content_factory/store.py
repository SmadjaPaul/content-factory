"""Persistance des Métadonnées : jamais de média binaire (règle AGENTS.md)."""

import json
import re
from typing import Any, Mapping, Protocol

from .errors import DependencyMissing, InvalidRequest

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


class MetadataStore(Protocol):
    """Stockage de lignes de métadonnées (tables logiques)."""

    def insert(self, table: str, row: Mapping[str, Any]) -> None: ...
    def get(self, table: str, row_id: str) -> dict[str, Any] | None: ...
    def list(self, table: str, **filters: Any) -> list[dict[str, Any]]: ...
    def update(self, table: str, row_id: str, values: Mapping[str, Any]) -> None: ...
    def delete(self, table: str, row_id: str) -> None: ...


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

    def insert(self, table: str, row: Mapping[str, Any]) -> None:
        assert_metadata_only(row)
        self._tables.setdefault(table, {})[str(row["id"])] = dict(row)

    def get(self, table: str, row_id: str) -> dict[str, Any] | None:
        row = self._tables.get(table, {}).get(str(row_id))
        return dict(row) if row is not None else None

    def list(self, table: str, **filters: Any) -> list[dict[str, Any]]:
        rows = self._tables.get(table, {}).values()
        return sorted((dict(row) for row in rows
                      if all(row.get(name) == value for name, value in filters.items())),
                      key=lambda row: str(row.get("id", "")))

    def update(self, table: str, row_id: str, values: Mapping[str, Any]) -> None:
        assert_metadata_only(values)
        rows = self._tables.setdefault(table, {})
        if str(row_id) not in rows:
            raise InvalidRequest(f"ligne inconnue : {table}/{row_id}")
        rows[str(row_id)].update(values)

    def delete(self, table: str, row_id: str) -> None:
        self._tables.get(table, {}).pop(str(row_id), None)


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

    def _sql(self, table: str, statement: str, params: list[Any]) -> list[dict[str, Any]]:
        with self._psycopg.connect(self._dsn) as conn, conn.cursor() as cur:
            cur.execute(statement.format(table=_ident(table)), params)
            names = [column.name for column in cur.description] if cur.description else []
            rows = [dict(zip(names, row)) for row in cur.fetchall()]
            conn.commit()
            return rows

    def insert(self, table: str, row: Mapping[str, Any]) -> None:
        assert_metadata_only(row)
        columns = [_ident(name) for name in row]
        self._sql(table, f"INSERT INTO {{table}} ({', '.join(columns)}) VALUES "
                         f"({', '.join(['%s'] * len(columns))})",
                  [self._adapt(row[name]) for name in columns])

    def get(self, table: str, row_id: str) -> dict[str, Any] | None:
        rows = self._sql(table, "SELECT * FROM {table} WHERE id = %s", [row_id])
        return rows[0] if rows else None

    def list(self, table: str, **filters: Any) -> list[dict[str, Any]]:
        clauses = [f"{_ident(name)} = %s" for name in filters]
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self._sql(table, f"SELECT * FROM {{table}}{where} ORDER BY id",
                         [self._adapt(value) for value in filters.values()])

    def update(self, table: str, row_id: str, values: Mapping[str, Any]) -> None:
        assert_metadata_only(values)
        columns = [_ident(name) for name in values]
        self._sql(table, f"UPDATE {{table}} SET {', '.join(f'{c} = %s' for c in columns)} "
                         f"WHERE id = %s",
                  [self._adapt(values[name]) for name in columns] + [row_id])

    def delete(self, table: str, row_id: str) -> None:
        self._sql(table, "DELETE FROM {table} WHERE id = %s", [row_id])
