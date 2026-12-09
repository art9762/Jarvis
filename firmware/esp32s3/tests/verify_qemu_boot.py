"""Boot the reference image in an isolated, offline Espressif QEMU fixture."""

import os
import shutil
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

BUILD_TIMEOUT = 300
BOOT_TIMEOUT = 15
BOOT_MARKERS = (
    "Found 8MB PSRAM device",
    "SPI SRAM memory test OK",
    "Calling app_main()",
    "wifi driver task:",
    "phy_init: phy_version",
)
BOOT_ERRORS = ("no such vaddr range", "load_partitions returned", "Guru Meditation")


def run(command: list[str], project: Path, log: Path, timeout: float) -> tuple[int | None, str]:
    with log.open("wb") as stream:
        process = subprocess.Popen(
            command,
            cwd=project,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            status = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            status = None
        finally:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=2)
    return status, log.read_text(errors="replace")


def check_boot(root: Path) -> None:
    firmware = Path(__file__).resolve().parents[1]
    project = root / "project"
    project.mkdir()
    for name in ("CMakeLists.txt", "sdkconfig.defaults"):
        shutil.copyfile(firmware / name, project / name)
    shutil.copytree(firmware / "main", project / "main")

    private = project / "private"
    private.mkdir()
    (private / "config.defaults").write_text(
        'CONFIG_JARVIS_WIFI_SSID="qemu-fixture"\n'
        'CONFIG_JARVIS_WIFI_PASSWORD="fixture-password"\n'
        'CONFIG_JARVIS_API_ORIGIN="https://jarvis-qemu.invalid"\n'
        'CONFIG_JARVIS_API_TOKEN="fixture-device-token"\n',
        encoding="utf-8",
    )
    key = private / "fixture-ca.key"
    status, log = run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=Jarvis QEMU fixture CA",
            "-keyout",
            str(key),
            "-out",
            str(private / "jarvis_ca.pem"),
        ],
        project,
        root / "certificate.log",
        timeout=15,
    )
    if status != 0:
        raise RuntimeError(f"Could not create the fixture certificate.\n{log}")
    key.unlink()

    status, log = run(["idf.py", "build"], project, root / "build.log", BUILD_TIMEOUT)
    if status != 0:
        raise RuntimeError("ESP-IDF build failed.\n" + "\n".join(log.splitlines()[-30:]))

    status, log = run(
        ["idf.py", "qemu", "--qemu-extra-args=-m 8M -nic none"],
        project,
        root / "boot.log",
        BOOT_TIMEOUT,
    )
    if (
        status is not None
        or any(marker not in log for marker in BOOT_MARKERS)
        or any(marker in log for marker in BOOT_ERRORS)
    ):
        raise RuntimeError("Expected boot markers are missing or incomplete.\n" + log[-5000:])
    print(
        "ESP32-S3 QEMU boot passed through PSRAM, app_main, and Wi-Fi driver into RF calibration."
    )


def main() -> int:
    for tool in ("idf.py", "qemu-system-xtensa", "openssl"):
        if shutil.which(tool) is None:
            print(f"Required tool missing from PATH: {tool}", file=sys.stderr)
            return 1
    try:
        with TemporaryDirectory(prefix="jarvis-esp-qemu-") as temporary:
            check_boot(Path(temporary))
    except (OSError, RuntimeError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
