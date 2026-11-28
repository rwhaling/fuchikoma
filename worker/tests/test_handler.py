"""Offline unit tests for fuchikoma-image using an in-process mock ComfyUI server."""

from __future__ import annotations

import base64
import io
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from PIL import Image

from comfy_client import ComfyClient, safe_subpath
from handler import dispatch


def _make_png(color=(120, 180, 220), size=(64, 96)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class MockComfyServer:
    def __init__(self):
        self.prompts: dict[str, dict] = {}
        self.images: dict[str, bytes] = {}
        self.counter = 0

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send_json(self, obj, code=200):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/system_stats":
                    return self._send_json({"system": {"comfyui_version": "0.30.0"}})
                if parsed.path == "/object_info":
                    return self._send_json({"UNETLoader": {}, "KSampler": {}, "SaveImage": {}})
                if parsed.path.startswith("/history/"):
                    pid = parsed.path.split("/")[-1]
                    if pid in outer.prompts:
                        return self._send_json(
                            {
                                pid: {
                                    "status": {"completed": True, "status_str": "success"},
                                    "outputs": {
                                        "9": {
                                            "images": [
                                                {
                                                    "filename": f"{pid}.png",
                                                    "subfolder": "",
                                                    "type": "output",
                                                }
                                            ]
                                        }
                                    },
                                }
                            }
                        )
                    return self._send_json({})
                if parsed.path == "/view":
                    qs = urllib.parse.parse_qs(parsed.query)
                    fname = qs["filename"][0]
                    data = outer.images[fname]
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.path == "/prompt":
                    length = int(self.headers.get("Content-Length", 0))
                    payload = json.loads(self.rfile.read(length))
                    outer.counter += 1
                    pid = f"p{outer.counter}"
                    outer.prompts[pid] = payload["prompt"]
                    outer.images[f"{pid}.png"] = _make_png((30 * outer.counter % 255, 100, 180))
                    return self._send_json({"prompt_id": pid})
                self.send_response(404)
                self.end_headers()

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def mock_comfy():
    srv = MockComfyServer()
    try:
        yield srv
    finally:
        srv.close()


def test_safe_subpath_blocks_traversal(tmp_path):
    assert safe_subpath(tmp_path, "a/b.png") == (tmp_path / "a/b.png").resolve()
    for bad in ("../etc/passwd", "/etc/passwd", "a/../../b", ""):
        with pytest.raises(ValueError):
            safe_subpath(tmp_path, bad)


def test_list_models_and_inspect(tmp_path, mock_comfy):
    (tmp_path / "models" / "loras").mkdir(parents=True)
    (tmp_path / "models" / "loras" / "demo.safetensors").write_bytes(b"x" * 1024)
    res = dispatch({"id": "j1", "input": {"action": "list_models"}}, volume_root=tmp_path)
    assert res["status"] == "ok"
    assert [m["name"] for m in res["models"]["loras"]] == ["demo.safetensors"]

    ins = dispatch(
        {"id": "j2", "input": {"action": "inspect"}},
        client=ComfyClient(mock_comfy.url),
        volume_root=tmp_path,
    )
    assert ins["status"] == "ok"
    assert "KSampler" in ins["nodes"]


def test_run_batch_and_fetch_image(tmp_path, mock_comfy):
    client = ComfyClient(mock_comfy.url)
    res = dispatch(
        {
            "id": "j3",
            "input": {
                "action": "run_batch",
                "run_id": "test-run-1",
                "jobs": [
                    {"id": "img_a", "workflow": {"9": {"class_type": "SaveImage"}}},
                    {"id": "img_b", "workflow": {"9": {"class_type": "SaveImage"}}},
                ],
            },
        },
        client=client,
        volume_root=tmp_path,
    )
    assert res["status"] == "ok"
    assert res["count"] == 2
    assert (tmp_path / "outputs" / "test-run-1" / "img_a.png").is_file()
    assert (tmp_path / "outputs" / "test-run-1" / "img_b.png").is_file()
    assert (tmp_path / "outputs" / "test-run-1" / "contact_sheet.jpg").is_file()
    assert (tmp_path / "outputs" / "test-run-1" / "manifest.jsonl").is_file()
    assert len(res["previews"]) == 2

    # Contact sheet decodes as valid JPEG
    sheet = Image.open(io.BytesIO(base64.b64decode(res["contact_sheet_b64"])))
    assert sheet.format == "JPEG"

    # fetch_image returns single image preview and raw PNG
    fetched = dispatch(
        {"id": "j4", "input": {"action": "fetch_image", "file": "test-run-1/img_a.png", "raw": True}},
        volume_root=tmp_path,
    )
    assert fetched["mime"] == "image/png"
    assert Image.open(io.BytesIO(base64.b64decode(fetched["data_b64"]))).size == (64, 96)
