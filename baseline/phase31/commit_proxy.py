"""Test-only PostgreSQL wire relay that can withhold authorization COMMIT replies."""
import asyncio
from datetime import datetime, timezone
import json
import struct


state = {"mode": None, "observed": []}


async def frame(reader):
    head = await reader.readexactly(5)
    length = struct.unpack("!I", head[1:])[0]
    if length < 4 or length > 64 * 1024 * 1024:
        raise ValueError("invalid PostgreSQL frame length")
    return head, await reader.readexactly(length - 4)


def fields(data):
    return data.split(b"\0")


async def relay(client_in, client_out):
    database_in, database_out = await asyncio.open_connection("db", 5432)
    prepared, portals = {}, {}
    authorized = False
    commit_candidate = False

    async def forward_client():
        nonlocal authorized, commit_candidate
        startup = await client_in.readexactly(4)
        length = struct.unpack("!I", startup)[0]
        database_out.write(startup + await client_in.readexactly(length - 4))
        await database_out.drain()
        while True:
            head, data = await frame(client_in)
            kind = head[:1]
            sql = b""
            if kind == b"P":
                name, statement, *_ = fields(data)
                prepared[name] = statement
            elif kind == b"B":
                portal, statement, *_ = fields(data)
                portals[portal] = prepared.get(statement, b"")
            elif kind == b"E":
                sql = portals.get(fields(data)[0], b"")
            elif kind == b"Q":
                sql = fields(data)[0]
            if b"/* agent_authorize */" in sql:
                authorized = True
            if sql.strip().upper() in (b"COMMIT", b"COMMIT;", b"ROLLBACK", b"ROLLBACK;"):
                commit_candidate = authorized and sql.strip().upper().startswith(b"COMMIT")
                authorized = False
            database_out.write(head + data)
            await database_out.drain()

    async def forward_database():
        nonlocal commit_candidate
        while True:
            head, data = await frame(database_in)
            if head[:1] == b"C" and data == b"COMMIT\0" and commit_candidate:
                commit_candidate = False
                mode = state["mode"]
                if mode:
                    state["mode"] = None
                    event = {"mode": mode, "postgres_reply": "COMMIT", "withheld": True,
                             "time": datetime.now(timezone.utc).isoformat()}
                    state["observed"].append(event)
                    print(json.dumps(event), flush=True)
                    if mode == "hold":
                        await asyncio.Future()  # Client exits or cancels while the reply is withheld.
                    return
            client_out.write(head + data)
            await client_out.drain()

    tasks = [asyncio.create_task(forward_client()), asyncio.create_task(forward_database())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        database_out.close()
        client_out.close()


async def control(reader, writer):
    try:
        first = (await reader.readline()).decode("ascii").split()
        while (line := await reader.readline()) not in (b"\r\n", b""):
            pass
        method, path, *_ = first
        if method == "POST" and path in ("/drop", "/hold"):
            state["mode"] = path[1:]
        elif method != "GET" or path != "/state":
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        body = json.dumps(state).encode("ascii")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                     + str(len(body)).encode("ascii") + b"\r\nConnection: close\r\n\r\n" + body)
        await writer.drain()
    finally:
        writer.close()


async def main():
    database = await asyncio.start_server(relay, "0.0.0.0", 5432)
    management = await asyncio.start_server(control, "0.0.0.0", 8081)
    async with database, management:
        await asyncio.gather(database.serve_forever(), management.serve_forever())


asyncio.run(main())
