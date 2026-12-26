"""A minimal SMTP server that remembers what it was sent."""

import asyncio
import contextlib


class FakeSmtp:
    def __init__(self, rcpt: str = "250 ok", greeting: str = "220 fake") -> None:
        self.rcpt, self.greeting = rcpt, greeting
        self.messages: list[tuple[str, str, bytes]] = []  # (from, to, raw)
        self.lines: list[str] = []
        self.port = 0

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        async def say(line: str) -> None:
            w.write(line.encode() + b"\r\n")
            await w.drain()

        sender = to = ""
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            await say(self.greeting)
            while line := (await r.readline()).decode().strip():
                self.lines.append(line)
                verb = line.split(":")[0].split(" ")[0].upper()
                if verb == "MAIL":
                    sender = line.split("<")[1].split(">")[0]
                    await say("250 ok")
                elif verb == "RCPT":
                    to = line.split("<")[1].split(">")[0]
                    await say(self.rcpt)
                elif verb == "DATA":
                    await say("354 go on")
                    raw = (await r.readuntil(b"\r\n.\r\n"))[:-3]
                    self.messages.append((sender, to, raw.replace(b"\r\n..", b"\r\n.")))
                    await say("250 queued")
                elif verb == "QUIT":
                    await say("221 bye")
                    break
                else:
                    await say("250 fake")  # EHLO without extensions, RSET, NOOP
        w.close()

    @contextlib.asynccontextmanager
    async def running(self):
        server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        async with server:
            yield self
