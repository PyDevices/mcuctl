# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""What `mcuctl clean` removes from a board, shared by the CLI and the panels' Clean command."""

from __future__ import annotations

import fnmatch
from typing import Any, Callable, Optional

# Debris left behind by agent iteration: scratch probe scripts, probe#capture
# targets, editor backups. Not everything an agent might ever write — a
# starting point tuned to what actually accumulates (mcuctl#17).
DEFAULT_CLEAN_PATTERNS: tuple[str, ...] = (
    "probe_*.py",
    "*.probe.py",
    "result.txt",
    "*.bak",
    "__pycache__",
    "*.pyc",
)


def find_debris(node: dict, patterns: list[str], out: list[dict]) -> None:
    """Walk an fs_tree() node, collecting matches. Does not descend into a
    matched directory — fs_rm_rf removes its whole subtree, so there is
    nothing further to find (or double-report) underneath it."""
    for child in node.get("children") or []:
        if any(fnmatch.fnmatch(child["name"], p) for p in patterns):
            out.append(child)
            continue
        if child.get("isDir"):
            find_debris(child, patterns, out)


def clean(
    tree: Callable[[str], dict],
    remove: Callable[[str, bool], Any],
    path: str = "/",
    patterns: Optional[list[str]] = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Find the debris under ``path`` and, unless ``dry_run``, remove it.

    ``tree(path)`` is the board's fs_tree; ``remove(path, is_dir)`` deletes one entry.
    """
    patterns = list(patterns or DEFAULT_CLEAN_PATTERNS)
    matched: list[dict] = []
    find_debris(tree(path), patterns, matched)
    if dry_run:
        return {
            "dry_run": True,
            "path": path,
            "patterns": patterns,
            "matched": [{"path": m["path"], "isDir": m["isDir"]} for m in matched],
        }
    removed: list[str] = []
    errors: list[dict] = []
    for m in matched:
        try:
            remove(m["path"], bool(m["isDir"]))
            removed.append(m["path"])
        except Exception as e:  # one stuck file doesn't stop the rest
            errors.append({"path": m["path"], "error": str(e)})
    return {"dry_run": False, "path": path, "patterns": patterns, "removed": removed, "errors": errors}
