"""Launch the packaged workspace on a private loopback port."""

import argparse
import asyncio
import os
import socket
from pathlib import Path
from threading import Thread

import uvicorn
from app.core.config import Settings
from app.main import create_app


async def serve(data_dir: Path, web_dir: Path, token: str) -> None:
    if not (web_dir / "index.html").is_file():
        raise RuntimeError("Packaged frontend is missing")
    settings = Settings(
        _env_file=None, data_dir=data_dir, reports_dir=data_dir / "reports"
    )
    application = create_app(settings, web_dir=web_dir, desktop_token=token)
    server = uvicorn.Server(
        uvicorn.Config(
            application,
            host="127.0.0.1",
            loop="none",
            http="h11",
            ws="none",
            lifespan="on",
            timeout_graceful_shutdown=5,
            access_log=False,
        )
    )
    loop = asyncio.get_running_loop()

    def stop_on_parent_exit() -> None:
        os.read(0, 1)
        loop.call_soon_threadsafe(setattr, server, "should_exit", True)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        print(f"FKJOB_PORT={listener.getsockname()[1]}", flush=True)
        Thread(target=stop_on_parent_exit, daemon=True).start()
        await server.serve(sockets=[listener])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    args = parser.parse_args()
    token = os.environ.pop("FKJOB_DESKTOP_TOKEN", "")
    if not token:
        raise RuntimeError("Desktop session token is missing")
    asyncio.run(serve(args.data_dir.resolve(), args.web_dir.resolve(), token))


if __name__ == "__main__":
    main()
