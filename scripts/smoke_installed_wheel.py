"""Check that the installed HydraLab wheel serves its own bundled web UI."""
from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from html.parser import HTMLParser
from zipfile import ZipFile


class ModuleScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        src = attrs.get("src") or ""
        if tag == "script" and attrs.get("type") == "module":
            if re.fullmatch(r"/assets/[a-zA-Z0-9_.-]+\.js", src):
                self.paths.append(src)


def expected_ui(wheel: Path) -> dict[str, bytes]:
    with ZipFile(wheel) as archive:
        index = archive.read("hydra/web/index.html")
        scripts = ModuleScripts()
        scripts.feed(index.decode("utf-8"))
        if not scripts.paths:
            raise ValueError("No bundled module script referenced by the wheel index")
        asset = scripts.paths[0]
        return {"/": index, asset: archive.read("hydra/web" + asset)}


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


def smoke(wheel: Path) -> None:
    if sys.prefix == sys.base_prefix:
        raise ValueError("Run the smoke test from a disposable virtual environment")
    expected = expected_ui(wheel)
    with tempfile.TemporaryDirectory(prefix="hydralab-wheel-") as directory:
        root = Path(directory)
        project = root / "project"
        project.mkdir()
        data = root / "data"
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("HYDRALAB_")}
        with subprocess.Popen(
            [sys.executable, "-I", "-m", "hydra.serve", "--project-root", str(project),
             "--app-data-root", str(data)],
            cwd=root, env=env,
        ) as proc:
            try:
                descriptor = data / "runtime" / "backend.json"
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        raise RuntimeError(f"Installed HydraLab exited early: {proc.returncode}")
                    try:
                        info = json.loads(descriptor.read_text(encoding="utf-8"))
                        port = info.get("port")
                        if info.get("pid") != proc.pid or info.get("host") != "127.0.0.1":
                            raise ValueError("Runtime descriptor does not match the launched loopback child")
                        if type(port) is not int or not 1 <= port <= 65535:
                            raise ValueError("Invalid loopback port")
                        verify_ui(port, expected)
                        return
                    except (FileNotFoundError, ConnectionError, TimeoutError):
                        time.sleep(0.2)
                raise TimeoutError("The installed HydraLab loopback server did not become ready")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("wheel", type=Path)
    smoke(cli.parse_args().wheel.resolve(strict=True))
