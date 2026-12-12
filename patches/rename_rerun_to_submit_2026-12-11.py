#!/usr/bin/env python3
"""
rename_rerun_to_submit_2026-12-11.py -- rename the watcher monitor's
"RE-RUN QT" button and dialog to "SUBMIT" (Mark, 2026-12-11), so Henry and
Haley read it as "create a submission", not "redo a bake".

User-facing text only. Identifiers (reflag_btn, ReflagDialog, reflag_dialog.py)
are unchanged, so nothing that imports them moves.

Usage (dry run by default), from BUF_Mac_watcher/:
    python3 patches/rename_rerun_to_submit_2026-12-11.py
    python3 patches/rename_rerun_to_submit_2026-12-11.py --apply

Every anchor must occur exactly once per file or nothing is written. Each file
is compile()d before writing and kept as its next numbered .bak.N. Idempotent.
"""

import os
import shutil
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                    "watcher_monitor")

EDITS = {
    "watcher_monitor.py": [
        ('self.reflag_btn = QPushButton("RE-RUN QT")',
         'self.reflag_btn = QPushButton("SUBMIT")'),
        ('self, "Re-run QT unavailable",',
         'self, "Submit unavailable",'),
    ],
    "reflag_dialog.py": [
        ('"RE-RUN QT" dialog for the watcher monitor: pick a shot, a task and one of\n'
         'its rendered versions, and write a fresh .render_complete_*.json flag so\n'
         'qt_watcher bakes and uploads it again on its next poll.',
         '"SUBMIT" dialog for the watcher monitor (was "RE-RUN QT" until\n'
         '2026-12-11): pick a shot, a task and one of its rendered versions, and\n'
         'write a fresh .render_complete_*.json flag so qt_watcher bakes it into\n'
         "today's submission package on its next poll -- no Nuke needed."),
        ('self.setWindowTitle("Re-run QT")',
         'self.setWindowTitle("Submit")'),
        ('title = QLabel("RE-RUN QT")',
         'title = QLabel("SUBMIT")'),
        ('setPlaceholderText("Re-run from QT Watcher monitor.")',
         'setPlaceholderText("Submitted from QT Watcher monitor.")'),
        ('so there is nothing to re-run until this task has',
         'so there is nothing to submit until this task has'),
    ],
    "flag_builder.py": [
        ('"description": description or "Re-run from QT Watcher monitor.",',
         '"description": description or "Submitted from QT Watcher monitor.",'),
    ],
    "external_render_dialog.py": [
        ('CDL/LUT/FRAME lamps are the same ones RE-RUN QT',
         'CDL/LUT/FRAME lamps are the same ones SUBMIT'),
        ('# -- Shot / task cascade (as RE-RUN QT) ',
         '# -- Shot / task cascade (as SUBMIT) -----'),
    ],
    "external_render.py": [
        ('from what RE-RUN QT writes;',
         'from what SUBMIT writes;'),
    ],
}


def next_bak(path):
    n = 1
    while os.path.exists("%s.bak.%d" % (path, n)):
        n += 1
    return "%s.bak.%d" % (path, n)


def main(argv):
    apply = "--apply" in argv
    plans = []
    for name, edits in EDITS.items():
        path = os.path.abspath(os.path.join(ROOT, name))
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        out = src
        done = 0
        for old, new in edits:
            if new in out and old not in out:
                done += 1
                continue
            count = out.count(old)
            if count != 1:
                print("ABORT: %s: anchor occurs %d times (need 1). Nothing "
                      "written.\n  %r" % (name, count, old))
                return 1
            out = out.replace(old, new, 1)
        try:
            compile(out, path, "exec")
        except SyntaxError as exc:
            print("ABORT: %s does not compile after edits: %s" % (name, exc))
            return 1
        if out == src:
            print("%s: already patched" % name)
            continue
        print("%s: %d edit(s) OK, compile OK" % (name, len(edits) - done))
        plans.append((path, out))

    if not plans:
        print("Nothing to do.")
        return 0
    if not apply:
        print("\nDRY RUN -- re-run with --apply to write.")
        return 0
    for path, out in plans:
        bak = next_bak(path)
        shutil.copy2(path, bak)
        with open(path, "w", encoding="utf-8") as f:
            f.write(out)
        print("Wrote %s  (backup %s)" % (path, os.path.basename(bak)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
