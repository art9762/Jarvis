import argparse
import asyncio
import fcntl
import ipaddress
import logging
import signal
import ssl
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import uvicorn

from .api import create_app
from .config import Config, load_environment, read_token
from .worker import Worker, worker_lock_path

logger = logging.getLogger(__name__)


def loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


async def run_worker(args: argparse.Namespace, config: Config) -> None:
    if args.id not in config.workers:
        raise ValueError("Unknown worker ID")
    worker_config = config.workers[args.id]
    url = urlsplit(args.url)
    if url.scheme != "https" and not (url.scheme == "http" and loopback(url.hostname)):
        raise ValueError("The coordinator URL requires HTTPS outside loopback")
    if (
        not url.hostname
        or url.username is not None
        or url.path not in ("", "/")
        or (url.query or url.fragment)
    ):
        raise ValueError("Use the coordinator origin as --url")

    verify = ssl.create_default_context(cafile=args.ca_cert) if args.ca_cert else True
    token = read_token(worker_config.token_env)
    lock_path = worker_lock_path(worker_config.journal)
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("The worker journal is already in use") from error
        async with httpx.AsyncClient(
            base_url=args.url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
            verify=verify,
            trust_env=False,
        ) as client:
            worker = Worker(worker_config, client)
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, stop.set)
            previous_error = None
            try:
                while not stop.is_set():
                    try:
                        await worker.step()
                        if previous_error is not None:
                            logger.info("Coordinator connection restored")
                        previous_error = None
                    except httpx.HTTPStatusError as error:
                        status = error.response.status_code
                        if status < 500:
                            raise ValueError(
                                f"Coordinator rejected worker request (HTTP {status})"
                            ) from error
                        failure = f"HTTP {status}"
                        if failure != previous_error:
                            logger.warning("Coordinator request failed (%s)", failure)
                        previous_error = failure
                    except httpx.RequestError as error:
                        failure = type(error).__name__
                        if failure != previous_error:
                            logger.warning("Coordinator request failed (%s)", failure)
                        previous_error = failure
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=1)
                    except TimeoutError:
                        continue
            finally:
                try:
                    await worker.close()
                except httpx.HTTPError:
                    logger.warning(
                        "Result retained in the worker journal for delivery after restart"
                    )
                for sig in (signal.SIGINT, signal.SIGTERM):
                    loop.remove_signal_handler(sig)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="jarvis")
    parser.add_argument("--config", type=Path, default=Path("jarvis.local.toml"))
    parser.add_argument("--env-file", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--ssl-certfile")
    serve.add_argument("--ssl-keyfile")

    worker = commands.add_parser("worker")
    worker.add_argument("--id", required=True)
    worker.add_argument("--url", default="http://127.0.0.1:8765")
    worker.add_argument("--ca-cert")

    args = parser.parse_args()
    try:
        if args.env_file is not None:
            load_environment(args.env_file)
        config = Config.load(args.config)
        if args.command == "serve":
            has_tls = bool(args.ssl_certfile and args.ssl_keyfile)
            if bool(args.ssl_certfile) != bool(args.ssl_keyfile):
                raise ValueError("Set both --ssl-certfile and --ssl-keyfile")
            if not has_tls and not loopback(args.host):
                raise ValueError("HTTPS is required outside loopback")
            uvicorn.run(
                create_app(config),
                host=args.host,
                port=args.port,
                ssl_certfile=args.ssl_certfile,
                ssl_keyfile=args.ssl_keyfile,
            )
        else:
            asyncio.run(run_worker(args, config))
    except (OSError, ValueError, RuntimeError) as error:
        print(f"jarvis: {error}", file=sys.stderr)
        raise SystemExit(1) from error
