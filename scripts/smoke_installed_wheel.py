"""Check that the installed HydraLab wheel starts its console command and serves its bundled web UI."""
from __future__ import annotations

import argparse
import http.client
import json
import multiprocessing
import os
from pathlib import Path
import re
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


def verify_console_help(root: Path) -> None:
    scripts = Path(sysconfig.get_path("scripts"))
    launcher = scripts / ("hydralab.exe" if os.name == "nt" else "hydralab")
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("HYDRALAB_", "PYTHON"))
    }
    result = subprocess.run(
        [str(launcher), "--help"], cwd=root, env=env,
        check=True, capture_output=True, text=True, timeout=15,
    )
    if not all(flag in result.stdout for flag in ("--project-root", "--app-data-root")):
        raise ValueError("Installed HydraLab CLI help is missing expected options")
    print("Installed HydraLab console command returned expected help")


def serve_installed(root: Path, project: Path, data: Path) -> None:
    os.chdir(root)
    for key in list(os.environ):
        if key.upper().startswith("HYDRALAB_"):
            del os.environ[key]

    from hydra import serve

    if not Path(serve.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError("HydraLab did not load from the disposable virtual environment")
    raise SystemExit(serve.serve(project_root=project, app_data_root_path=data))


def smoke(wheel: Path) -> None:
    if sys.prefix == sys.base_prefix:
        raise ValueError("Run the smoke test from a disposable virtual environment")
    expected = expected_ui(wheel)
    with tempfile.TemporaryDirectory(prefix="hydralab-wheel-") as directory:
        root = Path(directory)
        verify_console_help(root)
        project = root / "project"
        project.mkdir()
        data = root / "data"
        # Windows spawn tracks the interpreter directly, not the venv launcher.
        proc = multiprocessing.get_context("spawn").Process(
            target=serve_installed, args=(root, project, data),
        )
        proc.start()
        try:
            descriptor = data / "runtime" / "backend.json"
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if proc.exitcode is not None:
                    raise RuntimeError(f"Installed HydraLab exited early: {proc.exitcode}")
                try:
                    info = json.loads(descriptor.read_text(encoding="utf-8"))
                    port = info.get("port")
                    if info.get("pid") != proc.pid or info.get("host") != "127.0.0.1":
                        raise ValueError("Runtime descriptor does not match the launched loopback child")
                    if type(port) is not int or not 1 <= port <= 65535:
                        raise ValueError("Invalid loopback port")
                    verify_ui(port, expected)
                    print(f"Installed HydraLab served index and {len(expected) - 1} local assets matching the wheel")
                    return
                except (FileNotFoundError, ConnectionError, TimeoutError):
                    time.sleep(0.2)
            raise TimeoutError("The installed HydraLab loopback server did not become ready")
        finally:
            if proc.is_alive():
                proc.terminate()
            proc.join(timeout=5)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=5)
            proc.close()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("wheel", type=Path)
    smoke(cli.parse_args().wheel.resolve(strict=True))
