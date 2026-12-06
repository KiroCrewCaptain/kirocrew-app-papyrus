"""A saved document keeps the line endings the file already had (``store.write_file``).

The page reads a file through ``store.read_text_file`` (which folds CRLF to LF) and
saves what the editor holds, which always uses LF. A paper that a Windows editor or
a ``core.autocrlf=false`` checkout holds with CRLF must stay CRLF on disk, or one
edit rewrites every line and the next commit shows the whole file as changed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backend import store


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    proj = store.projects_dir(tmp_path / "papyrus-data") / "my-paper"
    proj.mkdir(parents=True)
    return proj


def _save_after_edit(project: Path, original: bytes, name: str = "main.tex") -> bytes:
    """Open the file the way the page does, append a line the way the editor does."""
    (project / name).write_bytes(original)
    shown = store.read_text_file(project, name)
    store.write_file(project, name, shown + "\\end{document}\n")
    return (project / name).read_bytes()


def test_a_crlf_file_stays_crlf_after_a_save(project: Path) -> None:
    saved = _save_after_edit(project, b"\\documentclass{article}\r\n\\begin{document}\r\n")
    assert saved == b"\\documentclass{article}\r\n\\begin{document}\r\n\\end{document}\r\n"


def test_a_crlf_bib_file_with_non_ascii_text_stays_crlf(project: Path) -> None:
    saved = _save_after_edit(
        project, "@book{a,\r\n title={Caf\u00e9}\r\n}\r\n".encode("utf-8"), "references.bib"
    )
    assert saved == "@book{a,\r\n title={Caf\u00e9}\r\n}\r\n\\end{document}\r\n".encode("utf-8")


def test_an_lf_file_stays_lf_after_a_save(project: Path) -> None:
    assert _save_after_edit(project, b"a\nb\n") == b"a\nb\n\\end{document}\n"


def test_a_mixed_file_is_saved_as_the_editor_sent_it(project: Path) -> None:
    assert _save_after_edit(project, b"a\r\nb\nc\r\n") == b"a\nb\nc\n\\end{document}\n"


def test_a_file_with_a_lone_cr_is_mixed(project: Path) -> None:
    """``read_text_file`` reads a lone CR as a line break, so the file is not all CRLF."""
    assert _save_after_edit(project, b"a\r\nb\rc\r\n") == b"a\nb\nc\n\\end{document}\n"


def test_a_crlf_split_by_the_read_limit_still_counts(project: Path) -> None:
    limit = store._CRLF_SNIFF_BYTES
    original = b"a" * (limit - 1) + b"\r\nb\r\n"
    assert original.index(b"\r\n") == limit - 1
    assert _save_after_edit(project, original) == original + b"\\end{document}\r\n"


def test_a_lone_cr_at_the_read_limit_is_mixed(project: Path) -> None:
    limit = store._CRLF_SNIFF_BYTES
    original = b"x\r\n" + b"a" * (limit - len(b"x\r\n") - 1) + b"\rb\r\n"
    assert original.index(b"\rb") == limit - 1
    saved = _save_after_edit(project, original)
    assert b"\r" not in saved


def test_crlf_sent_by_the_editor_is_not_doubled(project: Path) -> None:
    (project / "main.tex").write_bytes(b"a\r\n")
    store.write_file(project, "main.tex", "a\r\nb\n")
    assert (project / "main.tex").read_bytes() == b"a\r\nb\r\n"


def test_a_new_file_is_written_with_lf(project: Path) -> None:
    store.write_file(project, "new.tex", "a\nb\n")
    assert (project / "new.tex").read_bytes() == b"a\nb\n"


def test_an_empty_file_is_written_with_lf(project: Path) -> None:
    assert _save_after_edit(project, b"") == b"\\end{document}\n"


def test_a_crlf_save_over_the_cap_is_refused_and_the_file_kept(project: Path) -> None:
    """The cap counts the CRLF bytes that would land, which ``read_text_file`` checks."""
    original = b"a\r\n"
    (project / "main.tex").write_bytes(original)
    # At the cap as LF, so only the added carriage returns push it over.
    content = "a\n" * (store.MAX_FILE_BYTES // len("a\n"))
    assert len(content.encode("utf-8")) <= store.MAX_FILE_BYTES
    with pytest.raises(ValueError, match="content too large"):
        store.write_file(project, "main.tex", content)
    assert (project / "main.tex").read_bytes() == original
