"""Hard read-only guards for diagnostic scripts.

  * guard_engine(engine): every SQL statement must be a SELECT (or WITH ...
    SELECT). Anything else - INSERT/UPDATE/DELETE/MERGE/DDL/EXEC - raises
    before it reaches the database.
  * guard_session(session): commit() and flush-with-changes raise; the
    transaction is always rolled back on close.
  * ReadOnlyHypervisor(provider): exposes only list_snapshots(); every other
    attribute (create/delete/restore/power ...) raises. close() logs out of
    vCenter so no session is left behind.
"""
from __future__ import annotations

import re

from sqlalchemy import event

_ALLOWED_SQL = re.compile(r"^\s*(\(\s*)*(SELECT|WITH)\b", re.IGNORECASE)


class ReadOnlyViolation(RuntimeError):
    pass


def guard_engine(engine) -> None:
    @event.listens_for(engine, "before_cursor_execute")
    def _only_select(conn, cursor, statement, parameters, context, executemany):
        if not _ALLOWED_SQL.match(statement or ""):
            raise ReadOnlyViolation(f"blocked non-SELECT SQL: {statement[:80]!r}")


def guard_session(session) -> None:
    @event.listens_for(session, "before_flush")
    def _no_flush(sess, flush_context, instances):
        if sess.new or sess.dirty or sess.deleted:
            raise ReadOnlyViolation("blocked ORM flush (script is read-only)")

    def _no_commit():
        raise ReadOnlyViolation("blocked commit (script is read-only)")

    session.commit = _no_commit


class ReadOnlyHypervisor:
    def __init__(self, provider):
        self._p = provider

    def list_snapshots(self, server_ref):
        return self._p.list_snapshots(server_ref)

    def __getattr__(self, name):
        raise ReadOnlyViolation(f"blocked hypervisor call '{name}' (read-only)")

    def close(self) -> None:
        si = getattr(self._p, "_si", None)          # vSphere ServiceInstance
        if si is not None:
            try:
                from pyVim.connect import Disconnect
                Disconnect(si)
            except Exception:
                pass
