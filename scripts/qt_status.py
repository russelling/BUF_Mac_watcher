"""
qt_status -- one small JSON file per QT being made, on the share, so anyone
can see what is waiting, baking or done (Buffalo Farm shows them).

Written by qt_watcher.py (queued / packaging / done / failed), by
qt_bake_oiio.py while it bakes (frame progress and stage), and -- in the same
shape, with its own few lines -- by Make QT on an artist's machine
(config/nuke/tools/qt_make_job.py). Read by Buffalo Farm
(config/deadline/buffalo_farm/server.py, /api/qt).

WHERE
    <repo/pipeline>/config/flow/current/logs/qt_status/<source>__<key>.json
    (gitignored). Override with BUF_QT_STATUS_DIR. Found relative to this file
    so the same code works from the Mac mount and from Windows.

SCHEMA (every field optional except key, source, state, updated)
    key        the version name, e.g. 301_042_1000_INH_temp_v001
    source     "watcher" | "make_qt"
    state      "queued" | "baking" | "packaging" | "done" | "failed"
    stage      free text: "frames", "slate", "ProRes", "H.264", "DNx", ...
    done/total frames baked so far / frames in the shot
    version, shot, artist, host, pid, package, message
    started / updated / finished   ISO local time

Writing never raises: a status file is a courtesy, and must never cost a QT.
Writes are atomic (temp file + os.replace) so a reader never sees half a file.
"""

from __future__ import annotations

import datetime
import json
import os
import socket
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# scripts -> BUF_Mac_watcher -> alts -> flow ; then flow/current/logs/qt_status
DEFAULT_DIR = os.path.normpath(os.path.join(HERE, "..", "..", "..", "current", "logs", "qt_status"))
FLAG_PREFIXES = (".render_complete_", ".processed_", ".failed_")
_lock = threading.Lock()


def status_dir():
    return os.environ.get("BUF_QT_STATUS_DIR") or DEFAULT_DIR


def _now():
    # With the UTC offset: the watcher (Mac, Eastern) and Make QT (VMs, whose
    # clock zone may differ) write the same files, and Buffalo Farm compares
    # them with its own clock. (Naive local times until 2026-12-18 20:10.)
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def key_from_flag(flag_path):
    """'.render_complete_301_042_1000_INH_temp_v001.json' -> '301_042_1000_INH_temp_v001'."""
    name = os.path.basename(flag_path or "")
    for p in FLAG_PREFIXES:
        if name.startswith(p):
            name = name[len(p):]
            break
    return name[:-5] if name.endswith(".json") else name


def path_for(key, source="watcher"):
    return os.path.join(status_dir(), "%s__%s.json" % (source, key))


def read(key, source="watcher"):
    try:
        with open(path_for(key, source)) as fh:
            return json.load(fh)
    except Exception:
        return {}


def update(key, source="watcher", **fields):
    """Merge fields into the job's status file. Never raises."""
    if not key:
        return
    try:
        with _lock:
            d = status_dir()
            os.makedirs(d, exist_ok=True)
            path = path_for(key, source)
            cur = read(key, source)
            if fields.get("state") in ("queued", "baking") and cur.get("state") in ("done", "failed"):
                # a re-render of the same version: start the record afresh
                cur = {}
            cur.update(fields)
            cur.update(key=key, source=source, updated=_now())
            cur.setdefault("host", socket.gethostname())
            if fields.get("state") == "baking" and "started" not in cur:
                cur["started"] = cur["updated"]
            if fields.get("state") in ("done", "failed"):
                cur["finished"] = cur["updated"]
            tmp = "%s.%d.tmp" % (path, os.getpid())
            with open(tmp, "w") as fh:
                json.dump(cur, fh, indent=1)
            os.replace(tmp, path)
    except Exception:
        pass


class Progress(object):
    """Frame counter for one bake; writes at most every `every` seconds."""

    # 3 s, not faster: on the share a just-replaced file reads as empty from
    # other machines for a moment (seen 2026-12-18: a 0-byte status file), so
    # fewer writes mean fewer blinks; Buffalo Farm also keeps the last good copy.
    def __init__(self, key, total, source="watcher", every=3.0, stage="frames"):
        self.key, self.total, self.source, self.every = key, total, source, every
        self.done, self._last = 0, 0.0
        self._lock = threading.Lock()
        update(key, source, state="baking", stage=stage, done=0, total=total)

    def tick(self, n=1):
        with self._lock:
            self.done += n
            now = time.time()
            if now - self._last < self.every and self.done < self.total:
                return
            self._last = now
            done = self.done
        update(self.key, self.source, done=done, total=self.total)


def prune(days=7):
    """Delete status files untouched for `days`. Never raises."""
    try:
        cutoff = time.time() - days * 86400
        for name in os.listdir(status_dir()):
            p = os.path.join(status_dir(), name)
            if name.endswith(".json") and os.path.getmtime(p) < cutoff:
                os.remove(p)
    except Exception:
        pass
