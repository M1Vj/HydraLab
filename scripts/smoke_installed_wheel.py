"""Check that the installed HydraLab wheel starts its console command and serves its bundled web UI."""
from __future__ import annotations

import argparse
import http.client
import json
import multiprocessing
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit
from zipfile import ZipFile


class LocalAssets(HTMLParser):
    link_types = {"stylesheet", "modulepreload", "preload", "icon", "manifest"}

    def __init__(self):
        super().__init__()
        self.paths = set()
        self.has_module = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" or tag == "img":
            source = attrs.get("src")
        elif tag == "link" and self.link_types.intersection((attrs.get("rel") or "").lower().split()):
            source = attrs.get("href")
        else:
            return
        if not source:
            return
        url = urlsplit(source)
        if url.scheme or url.netloc or not url.path:
            return
        path = url.path.removeprefix("./").lstrip("/")
        if not re.fullmatch(r"[a-zA-Z0-9_./-]+", path) or any(
            part in ("", ".", "..") for part in path.split("/")
        ):
            raise ValueError("Unsupported local asset path in wheel index")
        self.paths.add("/" + path)
        if tag == "script" and attrs.get("type") == "module":
            self.has_module = True


def expected_ui(wheel: Path) -> dict[str, bytes]:
    with ZipFile(wheel) as archive:
        index = archive.read("hydra/web/index.html")
        assets = LocalAssets()
        assets.feed(index.decode("utf-8"))
        if not assets.has_module:
            raise ValueError("No bundled module script referenced by the wheel index")
        return {"/": index, **{path: archive.read("hydra/web" + path) for path in sorted(assets.paths)}}


def verify_ui(port: int, expected: dict[str, bytes]) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        for path, data in expected.items():
            conn.request("GET", path)
            response = conn.getresponse()
            if response.status != 200 or response.read(len(data) + 1) != data:
                raise ValueError(f"Installed wheel UI content did not match: {path}")
    finally:
        conn.close()


def isolated_env(root: Path) -> dict[str, str]:
    # Keep only OS execution essentials; the wheel smoke must never inherit a
    # workstation's project, credential, proxy, provider, or telemetry settings.
    essential = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE"}
    env = {key: value for key, value in os.environ.items() if key.upper() in essential}
    owned = {
        "HOME": "home", "USERPROFILE": "home", "TMPDIR": "tmp", "TMP": "tmp", "TEMP": "tmp",
        "XDG_CONFIG_HOME": "xdg-config", "XDG_DATA_HOME": "xdg-data", "XDG_CACHE_HOME": "xdg-cache",
        "APPDATA": "appdata", "LOCALAPPDATA": "localappdata", "HYDRA_HOME": "db",
    }
    for key, name in owned.items():
        directory = root / name
        directory.mkdir(exist_ok=True)
        env[key] = str(directory)
    env.update(HYDRALAB_SECRET_STORE="memory", FASTAPI_OTEL_AUTO_CONFIGURE="false", PYTHONNOUSERSITE="1")
    return env


def verify_console_help(root: Path) -> None:
    scripts = Path(sysconfig.get_path("scripts"))
    launcher = scripts / ("hydralab.exe" if os.name == "nt" else "hydralab")
    result = subprocess.run(
        [str(launcher), "--help"], cwd=root, env=isolated_env(root),
        check=True, capture_output=True, text=True, timeout=15,
    )
    if not all(flag in result.stdout for flag in ("--project-root", "--app-data-root")):
        raise ValueError("Installed HydraLab CLI help is missing expected options")
    print("Installed HydraLab console command returned expected help")


def verify_health(port: int) -> None:
    expected = {
        "/healthz": {"status": "ok", "host": "127.0.0.1"},
        "/api/health": {"status": "ok", "phase": "1"},
        "/readyz": {"status": "ready", "subsystems": {
            "sqlite": "ready", "migrations": "ready", "bind_host": "127.0.0.1",
        }},
    }
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        for path, body in expected.items():
            conn.request("GET", path)
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"Installed wheel health response did not match: {path}")
            data = response.read(4097)
            if len(data) > 4096 or json.loads(data) != body:
                raise ValueError(f"Installed wheel health response did not match: {path}")
    finally:
        conn.close()


def stop_child(proc) -> None:
    # Only terminate the process we started. Retain scratch if termination is
    # unconfirmed rather than removing files under a possibly live writer.
    if proc.is_alive():
        proc.terminate()
    proc.join(timeout=5)
    if proc.is_alive():
        proc.kill()
        proc.join(timeout=5)
    if proc.is_alive():
        raise RuntimeError("Installed wheel smoke child did not stop; scratch retained")
    proc.close()


def serve_installed(root: Path, project: Path, data: Path) -> None:
    os.chdir(root)
    env = isolated_env(root)
    os.environ.clear()
    os.environ.update(env)

    from hydra import serve

    if not Path(serve.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError("HydraLab did not load from the disposable virtual environment")
    raise SystemExit(serve.serve(project_root=project, app_data_root_path=data))


def smoke(wheel: Path) -> None:
    if sys.prefix == sys.base_prefix:
        raise ValueError("Run the smoke test from a disposable virtual environment")
    expected = expected_ui(wheel)
    root = Path(tempfile.mkdtemp(prefix="hydralab-wheel-"))
    proc = None
    start_attempted = False
    try:
        verify_console_help(root)
        project = root / "project"
        project.mkdir()
        data = root / "data"
        # Windows spawn tracks the interpreter directly, not the venv launcher.
        proc = multiprocessing.get_context("spawn").Process(
            target=serve_installed, args=(root, project, data),
        )
        env = isolated_env(root)
        ambient = os.environ.copy()
        try:
            os.environ.clear()
            os.environ.update(env)
            start_attempted = True
            proc.start()
        finally:
            os.environ.clear()
            os.environ.update(ambient)
        descriptor = data / "runtime" / "backend.json"
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if proc.exitcode is not None:
                raise RuntimeError(f"Installed HydraLab exited early: {proc.exitcode}")
            try:
                # The runtime descriptor is written in place before bind. A
                # partial read is retryable, but invalid complete identity or
                # malformed health responses must still fail immediately.
                try:
                    info = json.loads(descriptor.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    time.sleep(0.2)
                    continue
                port = info.get("port")
                if info.get("pid") != proc.pid or info.get("host") != "127.0.0.1":
                    raise ValueError("Runtime descriptor does not match the launched loopback child")
                if type(port) is not int or not 8765 <= port < 8800:
                    raise ValueError("Invalid loopback port")
                verify_health(port)
                verify_ui(port, expected)
                if not proc.is_alive():
                    raise RuntimeError("Installed HydraLab exited during smoke verification")
                print(f"Installed HydraLab health, readiness, index and {len(expected) - 1} local assets matched")
                return
            except (FileNotFoundError, ConnectionError, TimeoutError):
                time.sleep(0.2)
        raise TimeoutError("The installed HydraLab loopback server did not become ready")
    finally:
        if start_attempted:
            if proc is None or proc.pid is None:
                raise RuntimeError("Installed wheel smoke child start uncertain; scratch retained")
            stop_child(proc)
        shutil.rmtree(root)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("wheel", type=Path)
    smoke(cli.parse_args().wheel.resolve(strict=True))
