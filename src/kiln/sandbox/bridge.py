"""Runs *inside* the sandbox, with the system python3 and nothing else from Kiln.

Usage: python3 -I bridge.py SOCKET PORT [--key-file PATH] -- COMMAND...

- Listens on 127.0.0.1:PORT and forwards each connection to the host's egress
  proxy through the Unix socket SOCKET. The sandbox has no other network.
- With --key-file, reads an API key from PATH and exports it as
  ANTHROPIC_API_KEY for COMMAND only (it's never on a command line).
- Runs COMMAND with inherited stdio and exits with its exit code.

Standalone on purpose: it must not import anything from Kiln.
"""

import contextlib
import os
import signal
import socket
import subprocess
import sys
import threading


def pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)


def serve(listener: socket.socket, sock_path: str) -> None:
    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            return
        try:
            upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream.connect(sock_path)
        except OSError:
            client.close()
            continue
        threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
        threading.Thread(target=pump, args=(upstream, client), daemon=True).start()


def main(argv: list[str]) -> int:
    if "--" not in argv or len(argv) < 4:
        print("usage: bridge.py SOCKET PORT [--key-file PATH] -- COMMAND...", file=sys.stderr)
        return 2
    split = argv.index("--")
    opts, command = argv[:split], argv[split + 1 :]
    sock_path, port = opts[0], int(opts[1])
    env = dict(os.environ)
    if "--key-file" in opts:
        with open(opts[opts.index("--key-file") + 1]) as f:
            env["ANTHROPIC_API_KEY"] = f.read().strip()

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", port))
    listener.listen(64)
    threading.Thread(target=serve, args=(listener, sock_path), daemon=True).start()

    child = subprocess.Popen(command, env=env)

    def forward(signum: int, _frame: object) -> None:
        child.send_signal(signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, forward)
    return child.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
