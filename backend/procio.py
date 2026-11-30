"""Papyrus — the bound on what is kept from a child process's pipes.

One constant, shared by :mod:`.latex` and :mod:`.gitops`, because both spawn a child
whose output volume is decided by something outside our control and neither may
buffer it without a bound:

* the compiler prints whatever the ``.tex`` tells it to (``\\message`` in a loop,
  ``\\tracingall``, a package erroring once per line);
* ``git`` relays sideband progress from a REMOTE, so a hostile server chooses how much
  arrives.

Both have a display cap applied *after* the read (``MAX_LOG_CHARS``,
``MAX_OUTPUT_CHARS``), which bounds what is shown and not what is held — and with a
120s timeout that is a long window to write to memory at pipe speed, inside the
gateway's own process. So both hand this cap to the backend SDK's
``run_sandboxed_async`` as ``max_output_bytes``: it drains both pipes at once, keeps
at most the cap of each, and stops the child once either passes it.

Lives in its own module rather than being imported across the two: ``gitops`` and
``latex`` are siblings with no dependency between them today, and adding one so they can
share a constant would be the wrong trade.
"""

from __future__ import annotations

#: Hard cap on bytes RETAINED from each pipe.
#:
#: Generous relative to either caller's display cap on purpose: this is an OOM backstop,
#: not a display limit, and a diagnostics parser wants a real tail to work with. 4MB is
#: far more than any legitimate build or clone emits and small enough that several
#: concurrent ones cannot matter.
MAX_CAPTURED_OUTPUT_BYTES = 4 * 1024 * 1024
