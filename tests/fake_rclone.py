"""Minimal stand-in for rclone used by tests/smoke_sim.py (no network, no binary download).

Supports what app/sync.py calls: `version`, `about`, and
`copy SRC DST --files-from-raw LIST ...` with --use-json-log output on stderr.
FAKE_RCLONE_FAIL=1 makes copy fail after the first file (partial upload).
"""
import json
import os
import shutil
import sys


def main(argv):
    args = [a for a in argv if a]
    if "version" in args:
        print("rclone v0.0-fake")
        return 0
    if "about" in args:
        print(json.dumps({"total": 15e9, "used": 1e9, "free": 14e9}))
        return 0
    if "lsjson" in args:
        dst = args[args.index("lsjson") + 1]
        out = []
        for root, _d, files in os.walk(dst):
            for fn in files:
                full = os.path.join(root, fn)
                out.append({"Path": os.path.relpath(full, dst).replace(os.sep, "/"), "Size": os.path.getsize(full)})
        if not os.path.isdir(dst):
            sys.stderr.write("directory not found\n")
            return 3
        print(json.dumps(out))
        return 0
    if "copy" not in args:
        return 2
    i = args.index("copy")
    src, dst = args[i + 1], args[i + 2]
    lst = args[args.index("--files-from-raw") + 1]
    with open(lst, encoding="utf-8") as f:
        rels = [ln.strip() for ln in f if ln.strip()]
    fail = os.environ.get("FAKE_RCLONE_FAIL") == "1"
    for n, rel in enumerate(rels):
        if fail and n >= 1:
            sys.stderr.write(json.dumps({"level": "error", "msg": "Failed to copy: fake network error", "object": rel}) + "\n")
            return 1
        out = os.path.join(dst, rel)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        existed = os.path.exists(out)
        shutil.copy2(os.path.join(src, rel), out)
        sys.stderr.write(json.dumps({"level": "info", "object": rel,
                                     "msg": "Copied (replaced existing)" if existed else "Copied (new)"}) + "\n")
    sys.stderr.write(json.dumps({"level": "notice", "msg": "stats",
                                 "stats": {"transfers": len(rels), "bytes": 1, "totalBytes": 1, "speed": 1}}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
