#!/usr/bin/env python3
"""Forward a port of this machine to a test database that has an address of
its own.

The smoke tools talk only to a database on this machine (prepare_database.py
creates a user, so it refuses any other host). A CI runner can start the
throwaway database as a service container with another address than
127.0.0.1. This forwards 127.0.0.1:PORT to that container, so the DSN stays
local and the guard stays as it is.

    python tests/smoke_db/forward_port.py HOST [PORT] &

Listens on 127.0.0.1 only. HOST may be a name or an IPv4 or IPv6 address.
Standard library only; runs until it is killed.
"""

from __future__ import annotations

import asyncio
import sys

_CHUNK = 65536


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(_CHUNK):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _serve(
    host: str, port: int, listen_port: int, ready: asyncio.Event | None = None
) -> None:
    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            up_reader, up_writer = await asyncio.open_connection(host, port)
        except OSError:
            # The database is not listening yet: the caller sees a closed
            # connection and tries again, as it does without a forwarder.
            writer.close()
            return
        await asyncio.gather(
            _copy(reader, up_writer), _copy(up_reader, writer), return_exceptions=True
        )

    server = await asyncio.start_server(handle, "127.0.0.1", listen_port)
    if ready is not None:
        ready.set()
    async with server:
        await server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not 1 <= len(args) <= 3:
        print("usage: forward_port.py HOST [PORT] [LISTEN_PORT]", file=sys.stderr)
        return 2
    host = args[0]
    try:
        port = int(args[1]) if len(args) > 1 else 1521
        listen_port = int(args[2]) if len(args) > 2 else port
    except ValueError:
        print("PORT and LISTEN_PORT are numbers", file=sys.stderr)
        return 2
    print(f"forwarding 127.0.0.1:{listen_port} to {host} port {port}", flush=True)
    try:
        asyncio.run(_serve(host, port, listen_port))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
