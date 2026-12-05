#!/usr/bin/env python3
"""A tiny stand-in for the rclone CLI, used ONLY when real rclone is absent.

Implements the exact subset CloudPlay X calls (lsjson --stat, lsjson -R
--files-only, copyto [--max-size N]) for remotes named ``localtest:``.
It exercises our subprocess handling; it proves nothing about rclone or any
cloud.  Tests report which backend ran.
"""
import json
import os
import shutil
import sys


def local(spec):
    if not spec.startswith("localtest:"):
        print("fake rclone: unknown remote", file=sys.stderr)
        sys.exit(3)
    return spec[len("localtest:"):]


def main(argv):
    args = argv[1:]
    if not args:
        return 2
    cmd, rest = args[0], args[1:]
    if "--" not in rest:
        print("fake rclone: expected --", file=sys.stderr)
        return 2
    i = rest.index("--")
    flags, pos = rest[:i], rest[i + 1:]
    if cmd == "lsjson" and "--stat" in flags:
        p = local(pos[0])
        if not os.path.exists(p):
            print("Failed to lsjson: object not found", file=sys.stderr)
            return 3
        print(json.dumps({"Path": os.path.basename(p), "Size": -1 if os.path.isdir(p) else os.path.getsize(p),
                          "IsDir": os.path.isdir(p)}))
        return 0
    if cmd == "lsjson" and "-R" in flags:
        base = local(pos[0])
        if not os.path.isdir(base):
            print("directory not found", file=sys.stderr)
            return 3
        out = []
        for root, _d, files in os.walk(base):
            for n in files:
                f = os.path.join(root, n)
                out.append({"Path": os.path.relpath(f, base), "Size": os.path.getsize(f), "IsDir": False})
        print(json.dumps(out))
        return 0
    if cmd == "copyto":
        src, dst = local(pos[0]), pos[1]
        if not os.path.isfile(src):
            print("Failed to copyto: source not found", file=sys.stderr)
            return 3
        if "--max-size" in flags:
            print("can't limit to single files when using filters: " + pos[0], file=sys.stderr)
            return 1                                   # real rclone 1.60 rejects this combination
        if "--max-transfer" in flags and os.path.getsize(src) > int(flags[flags.index("--max-transfer") + 1]):
            print("Failed to copyto: max transfer limit reached as set by --max-transfer", file=sys.stderr)
            return 8                                   # real rclone aborts and writes nothing
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
        shutil.copyfile(src, dst)
        return 0
    if cmd == "version":
        print("rclone v0.0-fake")
        return 0
    print("fake rclone: unsupported", cmd, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
