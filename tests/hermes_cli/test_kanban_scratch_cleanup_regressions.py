"""Regression: scratch workspace cleanup must remove trees containing macOS ACL-locked folders."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_workspace as kbw


def _deny_delete_acl(path: Path) -> None:
    """Set ``group:everyone deny delete`` without spawning a process (macOS libc ACL API)."""
    import ctypes
    libc = ctypes.CDLL("libc.dylib", use_errno=True)
    libc.acl_from_text.restype = ctypes.c_void_p
    libc.acl_from_text.argtypes = [ctypes.c_char_p]
    libc.acl_set_file.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
    libc.acl_free.argtypes = [ctypes.c_void_p]
    acl = libc.acl_from_text(b"!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:deny:delete\n")
    assert acl, ctypes.get_errno()
    try:
        ACL_TYPE_EXTENDED = 0x00000100
        assert libc.acl_set_file(str(path).encode(), ACL_TYPE_EXTENDED, acl) == 0, ctypes.get_errno()
    finally:
        libc.acl_free(acl)


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS directory ACLs")
def test_scratch_cleanup_removes_tree_with_deny_delete_acl(kanban_home):
    """A worker that runs a tool with a fake HOME inside its scratch workspace leaves
    macOS-created folders (Documents, Library/Application Support) carrying the ACL
    ``group:everyone deny delete``. Completion must still remove the whole workspace."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="acl")
        ws = kbw.resolve_workspace(kb.get_task(conn, t))
        kbw.set_workspace_path(conn, t, ws)
        (ws / "big.bin").write_bytes(b"x" * 1024)
        locked = ws / "_tmp" / "home" / "Documents"
        locked.mkdir(parents=True)
        _deny_delete_acl(locked)

        assert kb.complete_task(conn, t, result="ok")

    assert not ws.exists(), "scratch workspace with an ACL-locked subfolder was left behind"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS directory ACLs")
def test_gc_reaps_archived_scratch_workspace_with_deny_delete_acl(kanban_home):
    """``kanban gc`` is the backstop for archived tasks; it must also remove a tree
    whose ACL-locked folder defeated the completion-time rmtree."""
    import argparse
    from hermes_cli import kanban_ops

    with kbc.connect() as conn:
        t = kb.create_task(conn, title="leftover")
        ws = kbw.resolve_workspace(kb.get_task(conn, t))
        kbw.set_workspace_path(conn, t, ws)
        locked = ws / "_tmp" / "home" / "Documents"
        locked.mkdir(parents=True)
        _deny_delete_acl(locked)
        assert kb.complete_task(conn, t, result="ok")
        assert kb.archive_task(conn, t)

    kanban_ops._cmd_gc(argparse.Namespace(event_retention_days=0, log_retention_days=0))
    assert not ws.exists(), "kanban gc left an archived task's ACL-locked scratch workspace on disk"
