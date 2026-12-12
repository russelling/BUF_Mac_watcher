#!/usr/bin/env python3
"""
sg_event_log_2026-12-11.py -- patch qt_watcher.py to record a ShotGrid
EventLogEntry when a flag finishes (QT ready in staging) or is quarantined
(bake errored out), for a Slack bot to poll.

EventLogEntry is used ON PURPOSE instead of a Note or a status change: it
notifies nobody (no Inbox, no activity stream, no email), so the Slack bot is
the only notification.

    event_type  BUF_QtWatcher_Ready    after bake + manifest + package release
    event_type  BUF_QtWatcher_Failed   when a flag is quarantined (.failed_)

Usage (dry run by default):
    python3 sg_event_log_2026-12-11.py [path/to/qt_watcher.py]
    python3 sg_event_log_2026-12-11.py [path/to/qt_watcher.py] --apply

Idempotent: a file that already carries the marker is left alone.
Every anchor must occur exactly once or nothing is written.
The result is compile()d before writing; the original is kept as the next
numbered .bak.N beside it.
"""

import os
import shutil
import sys

MARKER = "SG_EVENT_READY = "

DEFAULT_TARGET = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "qt_watcher.py")


EDITS = [
    # 1. socket, for the watcher host recorded in meta.
    (
        "import signal\nimport subprocess\n",
        "import signal\nimport socket\nimport subprocess\n",
    ),

    # 2. Config constants.
    (
        '# "delete" or "rename" — what to do with flag files after processing\n'
        'PROCESSED_ACTION = "rename"\n',
        '# "delete" or "rename" — what to do with flag files after processing\n'
        'PROCESSED_ACTION = "rename"\n'
        '\n'
        '# ShotGrid event records for the Slack bot (2026-12-11). One EventLogEntry\n'
        '# per flag that finishes or is quarantined -- see post_sg_event(). Set\n'
        '# SG_EVENTS_ENABLED = False to stop writing them; nothing else changes.\n'
        'SG_EVENTS_ENABLED = True\n'
        'SG_EVENT_READY = "BUF_QtWatcher_Ready"\n'
        'SG_EVENT_FAILED = "BUF_QtWatcher_Failed"\n'
        '# Bump if the meta layout changes, so the bot can tell old records apart.\n'
        'SG_EVENT_META_VERSION = 1\n'
        '# Longest failure reason kept in meta (bake stderr can be pages long).\n'
        'SG_EVENT_REASON_MAX_CHARS = 2000\n',
    ),

    # 3. Module state for the last error line.
    (
        "_stdout_is_log = None\n",
        "_stdout_is_log = None\n"
        "\n"
        "# Last ERROR / 'Bake failed' line logged since _reset_last_error(). Reset\n"
        "# before each flag, so when a flag is quarantined this is the reason its\n"
        "# final attempt failed. Feeds the BUF_QtWatcher_Failed event.\n"
        "_last_error = None\n",
    ),

    # 4. log() remembers error lines.
    (
        "    global _log_write_failed\n"
        "    timestamp = datetime.datetime.now().strftime(\"%Y-%m-%d %H:%M:%S\")\n",
        "    global _log_write_failed, _last_error\n"
        "    # An ERROR line (which carries the bake's stderr) always wins over the\n"
        "    # generic 'Bake failed for:' summary that follows it.\n"
        "    if msg.startswith(\"ERROR\") or (\n"
        "            msg.startswith(\"Bake failed\") and _last_error is None):\n"
        "        _last_error = msg\n"
        "    timestamp = datetime.datetime.now().strftime(\"%Y-%m-%d %H:%M:%S\")\n",
    ),

    # 5. quarantine_flag() returns the .failed_ path (None if it couldn't).
    (
        "            % (MAX_FLAG_FAILURES, failed_path))\n"
        "    except OSError as exc:\n"
        "        log(\"WARNING: could not quarantine %s: %s\" % (flag_path, exc))\n",
        "            % (MAX_FLAG_FAILURES, failed_path))\n"
        "        return failed_path\n"
        "    except OSError as exc:\n"
        "        log(\"WARNING: could not quarantine %s: %s\" % (flag_path, exc))\n"
        "        return None\n"
        "\n"
        "\n"
        "# ---------------------------------------------------------------------------\n"
        "# ShotGrid event records (2026-12-11)\n"
        "# ---------------------------------------------------------------------------\n"
        "# One EventLogEntry per finished or quarantined flag, for the Slack bot to\n"
        "# poll on event_type. EventLogEntry rather than a Note or a status change\n"
        "# ON PURPOSE: it notifies nobody -- no Inbox, no activity stream, no email\n"
        "# -- so Slack stays the only notification.\n"
        "#\n"
        "# These never raise and never fail a flag: by the time one is written the\n"
        "# bake is already done (or already given up on). A record that can't be\n"
        "# written is a WARNING in this log and nothing more.\n"
        "\n"
        "def _reset_last_error():\n"
        "    global _last_error\n"
        "    _last_error = None\n"
        "\n"
        "\n"
        "def _read_flag_quiet(path):\n"
        "    \"\"\"The flag's JSON as a dict, or {} if it can't be read.\"\"\"\n"
        "    try:\n"
        "        with open(path, \"r\") as f:\n"
        "            data = json.load(f)\n"
        "        return data if isinstance(data, dict) else {}\n"
        "    except Exception:\n"
        "        return {}\n"
        "\n"
        "\n"
        "def _event_label(data, flag_path):\n"
        "    \"\"\"'301_017_0020 comp v003' -- whatever of that the flag carries.\"\"\"\n"
        "    parts = [data.get(\"shot_code\") or data.get(\"entity_name\")\n"
        "             or os.path.basename(flag_path)]\n"
        "    if data.get(\"step\"):\n"
        "        parts.append(str(data[\"step\"]))\n"
        "    try:\n"
        "        parts.append(\"v%03d\" % int(data[\"version\"]))\n"
        "    except (KeyError, TypeError, ValueError):\n"
        "        pass\n"
        "    return \" \".join(parts)\n"
        "\n"
        "\n"
        "def post_sg_event(sg, event_type, flag_path, data, description, extra=None):\n"
        "    \"\"\"Write one EventLogEntry describing a flag. Never raises.\"\"\"\n"
        "    if not SG_EVENTS_ENABLED or sg is None:\n"
        "        return None\n"
        "    try:\n"
        "        data = data or {}\n"
        "        flag_type = data.get(\"type\", \"shot\")\n"
        "        meta = {\n"
        "            \"meta_version\":  SG_EVENT_META_VERSION,\n"
        "            \"flag_type\":     flag_type,\n"
        "            \"flag_path\":     flag_path,\n"
        "            \"watcher_host\":  socket.gethostname(),\n"
        "        }\n"
        "        for key in (\"shot_code\", \"entity_name\", \"asset_type\", \"episode\",\n"
        "                    \"sequence\", \"scene\", \"step\", \"version\",\n"
        "                    \"vendor_code\", \"submitted_for\", \"artist\", \"user_id\",\n"
        "                    \"task_id\", \"entity_type\", \"entity_id\",\n"
        "                    \"frame_first\", \"frame_last\", \"description\"):\n"
        "            if data.get(key) not in (None, \"\"):\n"
        "                meta[key] = data[key]\n"
        "        meta.update(extra or {})\n"
        "\n"
        "        entry = {\n"
        "            \"event_type\":  event_type,\n"
        "            \"description\": description,\n"
        "            \"meta\":        meta,\n"
        "        }\n"
        "        if data.get(\"project_id\"):\n"
        "            entry[\"project\"] = {\"type\": \"Project\",\n"
        "                                \"id\": int(data[\"project_id\"])}\n"
        "        entity = None\n"
        "        if data.get(\"entity_id\"):\n"
        "            entity_type = data.get(\"entity_type\") or (\n"
        "                \"Asset\" if flag_type == \"asset_turntable\" else \"Shot\")\n"
        "            entity = {\"type\": entity_type, \"id\": int(data[\"entity_id\"])}\n"
        "            entry[\"entity\"] = entity\n"
        "\n"
        "        try:\n"
        "            created = sg.create(\"EventLogEntry\", entry)\n"
        "        except Exception as exc:\n"
        "            if entity is None:\n"
        "                raise\n"
        "            # A stale or wrong entity_id must not cost the record: keep it\n"
        "            # in meta and say so, rather than losing the event.\n"
        "            log(\"WARNING: EventLogEntry with entity %s rejected (%s) -- \"\n"
        "                \"writing it without the entity link\" % (entity, exc))\n"
        "            entry.pop(\"entity\", None)\n"
        "            created = sg.create(\"EventLogEntry\", entry)\n"
        "        log(\"ShotGrid event %s recorded (EventLogEntry %s): %s\"\n"
        "            % (event_type, created.get(\"id\"), description))\n"
        "        return created\n"
        "    except Exception as exc:\n"
        "        log(\"WARNING: could not record ShotGrid event %s for %s: %s\"\n"
        "            % (event_type, flag_path, exc))\n"
        "        return None\n"
        "\n"
        "\n"
        "def post_ready_event(sg, flag_path, data, package_dir, movie_path):\n"
        "    post_sg_event(\n"
        "        sg, SG_EVENT_READY, flag_path, data,\n"
        "        \"QT ready in staging: %s\" % _event_label(data, flag_path),\n"
        "        extra={\"status\": \"ready\",\n"
        "               \"package_dir\": package_dir,\n"
        "               \"movie_path\": movie_path,\n"
        "               \"processed_flag_path\": flag_path.replace(\n"
        "                   \".render_complete_\", \".processed_\", 1)},\n"
        "    )\n"
        "\n"
        "\n"
        "def post_failed_event(sg, flag_path, failed_path, attempts, reason):\n"
        "    data = _read_flag_quiet(failed_path or flag_path)\n"
        "    reason = reason or \"no ERROR line was logged -- see qt_watcher.log\"\n"
        "    if len(reason) > SG_EVENT_REASON_MAX_CHARS:\n"
        "        reason = reason[:SG_EVENT_REASON_MAX_CHARS] + \" ...[truncated]\"\n"
        "    post_sg_event(\n"
        "        sg, SG_EVENT_FAILED, flag_path, data,\n"
        "        \"QT bake FAILED after %d attempts: %s\"\n"
        "        % (attempts, _event_label(data, flag_path)),\n"
        "        extra={\"status\": \"failed\",\n"
        "               \"attempts\": attempts,\n"
        "               \"reason\": reason,\n"
        "               \"failed_flag_path\": failed_path,\n"
        "               \"retry_hint\": \"rename .failed_ back to \"\n"
        "                             \".render_complete_ to requeue\"},\n"
        "    )\n",
    ),

    # 6. Ready event once the flag is consumed.
    (
        "    # ── Mark processed ───────────────────────────────────────────────────────\n"
        "    mark_processed(flag_path)\n"
        "    log(\"Processed: %s\" % flag_path)\n"
        "    return True\n",
        "    # ── Mark processed ───────────────────────────────────────────────────────\n"
        "    mark_processed(flag_path)\n"
        "    log(\"Processed: %s\" % flag_path)\n"
        "\n"
        "    # ── ShotGrid event for the Slack bot (2026-12-11) ─────────────────────────\n"
        "    # After the flag is consumed, so the record only ever describes a\n"
        "    # finished delivery. Never raises; see post_sg_event().\n"
        "    delivered_dir = package_dir\n"
        "    if os.path.basename(package_dir).startswith(buf_submission.BUILDING_PREFIX):\n"
        "        delivered_dir = str(released)\n"
        "    post_ready_event(\n"
        "        sg, flag_path, data, delivered_dir,\n"
        "        os.path.join(delivered_dir, os.path.relpath(primary_path, package_dir)))\n"
        "    return True\n",
    ),

    # 7. Reset the error line before each flag.
    (
        "            for flag_path in flags:\n"
        "                try:\n"
        "                    handled = process_flag(tk, sg, flag_path)\n",
        "            for flag_path in flags:\n"
        "                _reset_last_error()\n"
        "                try:\n"
        "                    handled = process_flag(tk, sg, flag_path)\n",
    ),

    # 8. Failed event at quarantine.
    (
        "                if failures >= MAX_FLAG_FAILURES:\n"
        "                    quarantine_flag(flag_path)\n"
        "                    failure_counts.pop(flag_path, None)\n",
        "                if failures >= MAX_FLAG_FAILURES:\n"
        "                    failed_path = quarantine_flag(flag_path)\n"
        "                    failure_counts.pop(flag_path, None)\n"
        "                    post_failed_event(sg, flag_path, failed_path,\n"
        "                                      failures, _last_error)\n",
    ),
]


def next_bak(path):
    n = 1
    while os.path.exists("%s.bak.%d" % (path, n)):
        n += 1
    return "%s.bak.%d" % (path, n)


def main(argv):
    apply = "--apply" in argv
    args = [a for a in argv if not a.startswith("--")]
    target = os.path.abspath(args[0] if args else DEFAULT_TARGET)

    with open(target, "r", encoding="utf-8") as f:
        src = f.read()

    if MARKER in src:
        print("Already patched (found %r) -- nothing to do: %s" % (MARKER, target))
        return 0

    out = src
    for i, (old, new) in enumerate(EDITS, 1):
        count = out.count(old)
        if count != 1:
            print("ABORT: edit %d anchor occurs %d times (need exactly 1). "
                  "Nothing written.\n--- anchor ---\n%s" % (i, count, old))
            return 1
        out = out.replace(old, new, 1)
        print("edit %d: anchor OK" % i)

    try:
        compile(out, target, "exec")
    except SyntaxError as exc:
        print("ABORT: patched file does not compile: %s. Nothing written." % exc)
        return 1
    print("compile(): OK")

    if not apply:
        print("\nDRY RUN -- re-run with --apply to write %s" % target)
        return 0

    bak = next_bak(target)
    shutil.copy2(target, bak)
    with open(target, "w", encoding="utf-8") as f:
        f.write(out)
    print("\nWrote %s\nBackup  %s" % (target, bak))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
