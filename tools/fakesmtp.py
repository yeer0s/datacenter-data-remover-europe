#!/usr/bin/env python3
"""A tiny SMTP server for tests (WP08a).

The server speaks just enough SMTP for ``smtplib`` and for the mailer's own
low-level ``mail``/``rcpt``/``data`` calls: ``EHLO``/``HELO``, ``MAIL FROM``,
``RCPT TO``, ``DATA``, ``RSET``, ``NOOP`` and ``QUIT``.

Recipient behaviour is chosen from the local part:

* containing ``bounce``   -> ``550 5.1.1 User unknown`` at ``RCPT``;
* containing ``tempfail`` -> ``451 4.3.0 Try again later`` at ``RCPT``;
* containing ``hangup``   -> the transaction is accepted, then the socket is
  closed after the end of ``DATA`` without a reply;
* anything else           -> ``250 2.0.0 Ok: queued as FAKE<n>``.

Every queued message is appended to ``.messages`` as
``{"mail_from": str, "rcpt": [str], "data_bytes": bytes}``, and the name of every
``EHLO``/``HELO`` to ``.greetings`` (R41).  With
``--maildir DIR`` the same bytes are also written to ``DIR/<n>.eml``.

The server is only for ``127.0.0.1`` and is never part of the shipped
package, so it may open sockets (PLAN.md section 6.0 rules 3 and 7).

Usage::

    python tools/fakesmtp.py --port 2525 --maildir .tmp_mail
"""

from __future__ import annotations

import argparse
import socketserver
import sys
import threading
from pathlib import Path

_LINE_LIMIT = 65536


def _address(rest: bytes) -> str:
    """Return the address inside ``<...>`` (or the first token)."""
    rest = rest.strip()
    if b"<" in rest and b">" in rest:
        rest = rest[rest.index(b"<") + 1 : rest.index(b">")]
    else:
        rest = rest.split(b" ", 1)[0]
    return rest.decode("ascii", "replace")


def _local_part(address: str) -> str:
    return address.rsplit("@", 1)[0].lower()


class _FakeSmtpHandler(socketserver.StreamRequestHandler):
    """One SMTP conversation."""

    def handle(self) -> None:
        try:
            self._conversation()
        except _Disconnect:
            return

    def _conversation(self) -> None:  # noqa: C901 - a small protocol state machine
        server: "_Server" = self.server  # type: ignore[assignment]
        self._reply(b"220 fake-smtp ready\r\n")

        mail_from: str | None = None
        recipients: list[str] = []

        while True:
            line = self.rfile.readline(_LINE_LIMIT)
            if not line:
                return
            raw = line.rstrip(b"\r\n")
            if not raw:
                continue
            command = raw.upper()

            if command.startswith(b"EHLO") or command.startswith(b"HELO"):
                mail_from, recipients = None, []
                server.owner.record_greeting(raw[4:].strip().decode("ascii", "replace"))
                self._reply(b"250-fake-smtp\r\n250 HELP\r\n")
            elif command.startswith(b"MAIL FROM:"):
                if mail_from is not None:
                    self._reply(b"503 5.5.1 nested MAIL command\r\n")
                    continue
                mail_from = _address(raw.split(b":", 1)[1])
                recipients = []
                self._reply(b"250 2.1.0 Ok\r\n")
            elif command.startswith(b"RCPT TO:"):
                address = _address(raw.split(b":", 1)[1])
                local = _local_part(address)
                if "bounce" in local:
                    self._reply(b"550 5.1.1 User unknown\r\n")
                elif "tempfail" in local:
                    self._reply(b"451 4.3.0 Try again later\r\n")
                else:
                    recipients.append(address)
                    self._reply(b"250 2.1.5 Ok\r\n")
            elif command.startswith(b"DATA"):
                if not recipients:
                    self._reply(b"503 5.5.1 Need RCPT first\r\n")
                    continue
                self._reply(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                data = self._read_data()
                if data is None:
                    return
                if any("hangup" in _local_part(item) for item in recipients):
                    self.request.close()
                    return
                number = server.owner.record(
                    mail_from or "", list(recipients), data
                )
                self._reply(
                    f"250 2.0.0 Ok: queued as FAKE{number}\r\n".encode("ascii")
                )
                mail_from, recipients = None, []
            elif command.startswith(b"RSET"):
                mail_from, recipients = None, []
                self._reply(b"250 2.0.0 Ok\r\n")
            elif command.startswith(b"NOOP"):
                self._reply(b"250 2.0.0 Ok\r\n")
            elif command.startswith(b"QUIT"):
                self._reply(b"221 2.0.0 Bye\r\n")
                return
            else:
                self._reply(b"502 5.5.2 Command not implemented\r\n")

    def _read_data(self) -> bytes | None:
        """Read a DATA block, undoing dot-stuffing; ``None`` on a closed socket."""
        lines: list[bytes] = []
        while True:
            line = self.rfile.readline(_LINE_LIMIT)
            if not line:
                return None
            if line in (b".\r\n", b".\n"):
                return b"".join(lines)
            if line.startswith(b"."):
                line = line[1:]
            lines.append(line)

    def _reply(self, payload: bytes) -> None:
        try:
            self.wfile.write(payload)
            self.wfile.flush()
        except OSError:
            # The client hung up; the conversation is over.
            raise _Disconnect

    def finish(self) -> None:
        try:
            super().finish()
        except OSError:
            pass


class _Disconnect(Exception):
    """Internal marker: the peer closed the connection."""


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, handler, *, owner: "FakeSMTP"):
        self.owner = owner
        super().__init__(address, handler)


class FakeSMTP:
    """A threaded fake SMTP server bound to ``127.0.0.1``.

    Port ``0`` asks the OS for a free port; the chosen port is ``.port``.
    """

    def __init__(
        self,
        port: int = 0,
        *,
        maildir: str | Path | None = None,
        host: str = "127.0.0.1",
    ) -> None:
        self.messages: list[dict] = []
        self.greetings: list[str] = []
        self._lock = threading.Lock()
        self._counter = 0
        self._thread: threading.Thread | None = None
        self.maildir = Path(maildir) if maildir is not None else None
        if self.maildir is not None:
            self.maildir.mkdir(parents=True, exist_ok=True)
        self._server = _Server((host, port), _FakeSmtpHandler, owner=self)
        self.host, self.port = self._server.server_address[:2]

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> "FakeSMTP":
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="fakesmtp",
                daemon=True,
            )
            self._thread.start()
        return self

    def stop(self) -> None:
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join(timeout=5)
            self._thread = None
        self._server.server_close()

    def __enter__(self) -> "FakeSMTP":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    # -- recording ---------------------------------------------------------
    def record_greeting(self, name: str) -> None:
        """Store the name a client gave in ``EHLO``/``HELO`` (R41: no computer name reaches it)."""
        with self._lock:
            self.greetings.append(name)

    def record(self, mail_from: str, rcpt: list[str], data: bytes) -> int:
        """Store one queued message and return its 1-based number."""
        with self._lock:
            self._counter += 1
            number = self._counter
            self.messages.append(
                {"mail_from": mail_from, "rcpt": list(rcpt), "data_bytes": data}
            )
            if self.maildir is not None:
                (self.maildir / f"{number}.eml").write_bytes(data)
        return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A fake SMTP server for tests.")
    parser.add_argument(
        "--port", type=int, default=2525, help="port to listen on (0 = any free port)"
    )
    parser.add_argument(
        "--maildir", default=None, help="also write each message to DIR/<n>.eml"
    )
    args = parser.parse_args(argv)

    server = FakeSMTP(port=args.port, maildir=args.maildir).start()
    print(
        f"fake smtp listening on 127.0.0.1:{server.port}",
        flush=True,
    )
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
