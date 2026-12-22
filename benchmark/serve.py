"""Run a single local Uvicorn service with a socket-compatible event loop."""

import asyncio
import sys

import uvicorn


if __name__ == "__main__":
    config = uvicorn.Config(
        "main:app", host="127.0.0.1", port=int(sys.argv[1]), access_log=False,
    )
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(uvicorn.Server(config).serve(), loop_factory=loop_factory)
