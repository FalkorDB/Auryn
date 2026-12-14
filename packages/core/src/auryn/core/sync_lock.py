"""One resync per repo at a time (ADR 0003: "a per-repo lock in `run/`").

Every git hook fires `auryn sync <repo> &`, so a burst of commits starts many at once.
Unserialized they interleave their reads and writes of the same project's subgraph and leave it
wrong while the last one to finish reports it current. `sync_lock` makes them take turns, and
sends all but ONE waiter home: a sync that starts after the one in progress reads the working
tree as it is then, so a single queued sync already covers every trigger that arrived in the
meantime.

`auryn ingest dir` and the MCP `index_repository` tool write the same subgraph, so they take
their turn under this lock too (`queue_one=False`), and keep it until a background deep pass
they started is done. `auryn ingest repo` (a ref, read through the clone cache) does not.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from pathlib import Path

try:
    import fcntl
except ImportError:  # native Windows -- no fcntl; syncs there stay unserialized, as before
    fcntl = None

from auryn.core.home import run_dir
from auryn.core.project import directory_key

logger = logging.getLogger(__name__)


@contextlib.contextmanager
def sync_lock(local_dir: Path, *, queue_one: bool = True) -> Iterator[bool]:
    """Serialize the syncs of `local_dir`: yield True once it is this sync's turn (blocking while
    another runs), or False straight away when one is already waiting its turn -- this one is
    redundant.

    `queue_one=False` is for a sync the queued one would NOT cover -- it asks for a deep pass,
    targets another server, or is an explicit ingest: it never steps aside, it just waits for its
    turn."""
    if fcntl is None:
        yield True
        return
    run_dir().mkdir(parents=True, exist_ok=True)
    # basename + a hash of the path -- its tail, so a very long basename still fits a file name.
    # The directory's own name, never the graph's: under a pinned graph ($AURYN_GRAPH) every
    # directory would share one lock, and a process holding one would wait forever on another.
    stem = run_dir() / f"sync-{directory_key(local_dir)[-200:]}"
    with open(f"{stem}.queued", "w") as queued, open(f"{stem}.lock", "w") as running:
        if queue_one:
            try:
                fcntl.flock(queued, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:  # held: one is queued already (any other error is a real one)
                yield False
                return
        try:
            fcntl.flock(running, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:  # a sync is in progress: say what we are waiting for, then wait
            logger.info("Waiting for the running sync of %s to finish", local_dir)
            fcntl.flock(running, fcntl.LOCK_EX)
        if queue_one:
            fcntl.flock(queued, fcntl.LOCK_UN)  # running now: the next trigger may queue behind us
        try:
            yield True
        finally:
            fcntl.flock(running, fcntl.LOCK_UN)
