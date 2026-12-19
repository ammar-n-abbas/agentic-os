#!/usr/bin/env python3
"""Tiny QMP client for the test VM: `qmp.py screendump out.png`, `qmp.py sendkey ctrl-alt-f2`,
`qmp.py type "text"`, `qmp.py quit`."""
import json
import socket
import sys

KEYS = {" ": "spc", "\n": "ret", "-": "minus", ".": "dot", "/": "slash", "'": "apostrophe",
        ",": "comma", ":": ("shift", "semicolon"), "_": ("shift", "minus"),
        '"': ("shift", "apostrophe"), "?": ("shift", "slash"), "!": ("shift", "1"),
        ";": "semicolon", "=": "equal", "`": "grave_accent", "\\": "backslash",
        "[": "bracket_left", "]": "bracket_right", ">": ("shift", "dot"),
        "<": ("shift", "comma"), "|": ("shift", "backslash"), "~": ("shift", "grave_accent"),
        "$": ("shift", "4"), "&": ("shift", "7"), "*": ("shift", "8"), "(": ("shift", "9"),
        ")": ("shift", "0"), "+": ("shift", "equal"), "{": ("shift", "bracket_left"),
        "}": ("shift", "bracket_right"), "@": ("shift", "2"), "#": ("shift", "3"),
        "%": ("shift", "5"), "^": ("shift", "6")}


def cmd(sock, f, execute, **arguments):
    sock.sendall(json.dumps({"execute": execute, "arguments": arguments}).encode())
    while True:
        msg = json.loads(f.readline())
        if "return" in msg or "error" in msg:
            return msg


def keys_for(ch):
    k = KEYS.get(ch)
    if k is None:
        return ["shift", ch.lower()] if ch.isupper() else [ch]
    return list(k) if isinstance(k, tuple) else [k]


def main():
    sock = socket.socket(socket.AF_UNIX)
    sock.connect("/out/qmp.sock")
    f = sock.makefile()
    f.readline()  # greeting
    cmd(sock, f, "qmp_capabilities")
    action, *rest = sys.argv[1:]
    if action == "screendump":
        print(cmd(sock, f, "screendump", filename=rest[0], format="png"))
    elif action == "sendkey":
        print(cmd(sock, f, "send-key", keys=[{"type": "qcode", "data": k}
                                            for k in rest[0].split("-")]))
    elif action == "type":
        for ch in rest[0]:
            cmd(sock, f, "send-key", keys=[{"type": "qcode", "data": k} for k in keys_for(ch)])
    elif action == "quit":
        print(cmd(sock, f, "quit"))


if __name__ == "__main__":
    main()
