"""Small platform helpers Papyrus used from ``kiro_crew.platform_compat``.

The constants and the two file helpers are restated here: they are a few lines
each, carry no security decision, and are exercised by this repository's tests
on every OS the manifest names. Killing a child is not among them: every child
runs through the backend SDK's ``run_sandboxed_async`` (see ``_host``), which
kills its own process group and tree on a timeout or a cancel.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import sys
from typing import Any

logger = logging.getLogger("kirocrew.app.papyrus")

IS_WINDOWS: bool = sys.platform == "win32"
IS_POSIX: bool = not IS_WINDOWS


def strip_extended_length_prefix(path: Any) -> Any:
    r"""*path* without Windows' extended-length prefix; unchanged elsewhere.

    ``Path.resolve()`` can return ``\\?\C:\...`` for one side of a comparison and
    the plain spelling for the other, and the lone prefix then reads as an
    escape. LEXICAL on purpose: resolving again could bless a redirect.
    """
    text = str(path)
    if text.startswith("\\\\?\\UNC\\"):
        return type(path)("\\\\" + text[8:])
    if text.startswith("\\\\?\\"):
        return type(path)(text[4:])
    return path


def _clear_readonly_and_retry(func: Any, target: str, exc: BaseException) -> None:
    if isinstance(exc, FileNotFoundError):
        return
    try:
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        raise exc from None
    func(target)


def rmtree_force(path: str | os.PathLike) -> bool:
    """Remove a tree, defeating Windows read-only files. Never raises.

    Returns whether *path* is gone afterwards. ``ignore_errors=True`` is wrong for
    a git checkout: on Windows the read-only loose objects refuse to unlink, the
    failure is swallowed, and the caller reports success over a tree still on
    disk.
    """
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_clear_readonly_and_retry)
        else:  # pragma: no cover - the gateway requires Python 3.12+

            def _legacy(func: Any, target: str, exc_info: Any) -> None:
                _clear_readonly_and_retry(func, target, exc_info[1])

            shutil.rmtree(path, onerror=_legacy)
    except FileNotFoundError:
        return not os.path.lexists(path)
    except OSError:
        logger.warning("papyrus: cannot remove %s", path)
        return False
    return not os.path.lexists(path)
