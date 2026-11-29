"""The image worker's side of contracts/image-worker/ (see docs/image-api.md).

Each example request is run through the real handler (against the mock
ComfyUI server); the response must have every field the matching example
response has, with the same JSON type. The chat worker's tests feed the same
example responses to its image broker, so a field renamed on one side fails
the other side's tests.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import handler
from comfy_client import ComfyClient, ComfyTimeout
from handler import dispatch
from test_handler import MockComfyServer

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts" / "image-worker"


def load(name: str) -> dict:
    return json.loads((CONTRACTS / name).read_text(encoding="utf-8"))


def _kind(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    return type(v).__name__


def assert_same_shape(example, actual, path="$"):
    assert _kind(actual) == _kind(example), f"{path}: {_kind(actual)} != {_kind(example)}"
    if isinstance(example, dict):
        for key, value in example.items():
            assert key in actual, f"{path}.{key} missing"
            assert_same_shape(value, actual[key], f"{path}.{key}")
    elif isinstance(example, list) and example:
        assert actual, f"{path}: empty list"
        assert_same_shape(example[0], actual[0], f"{path}[0]")


@pytest.fixture()
def comfy():
    srv = MockComfyServer()
    try:
        yield srv
    finally:
        srv.close()


def test_examples_exist():
    names = {p.name for p in CONTRACTS.glob("*.json")}
    for action in ("list_models", "run_batch", "fetch_image"):
        assert f"{action}.request.json" in names and f"{action}.response.json" in names
    assert "error.response.json" in names and "run_batch.partial.response.json" in names


def test_list_models_matches_contract(tmp_path):
    for folder, name in (("checkpoints", "example-model.safetensors"), ("loras", "example-lora.safetensors")):
        (tmp_path / "models" / folder).mkdir(parents=True)
        (tmp_path / "models" / folder / name).write_bytes(b"x" * 2048)
    out = dispatch(load("list_models.request.json"), volume_root=tmp_path)
    assert_same_shape(load("list_models.response.json"), out)


def test_run_batch_and_fetch_match_contract(tmp_path, comfy):
    client = ComfyClient(comfy.url)
    out = dispatch(load("run_batch.request.json"), client=client, volume_root=tmp_path)
    assert_same_shape(load("run_batch.response.json"), out)
    assert out["results"][0]["files"] == ["fk-example-1/cat.png"]  # the file the fetch example asks for

    fetched = dispatch(load("fetch_image.request.json"), volume_root=tmp_path)
    assert_same_shape(load("fetch_image.response.json"), fetched)


def test_partial_batch_matches_contract(tmp_path, comfy, monkeypatch):
    class OneThenTimeout(ComfyClient):
        calls = 0

        def run_workflow(self, workflow, timeout=600.0, poll=1.0):
            OneThenTimeout.calls += 1
            if OneThenTimeout.calls == 1:
                return super().run_workflow(workflow, timeout, poll)
            raise ComfyTimeout("timed out after 140s")

        def interrupt(self):
            pass

    monkeypatch.setattr(handler, "MIN_SECONDS_PER_JOB", 30.0)
    req = {"input": {"action": "run_batch", "run_id": "fk-example-2", "jobs": [
        {"id": i, "workflow": {"9": {"class_type": "SaveImage"}}} for i in ("a", "b")
    ]}}
    out = dispatch(req, client=OneThenTimeout(comfy.url), volume_root=tmp_path)
    example = load("run_batch.partial.response.json")
    example["skipped"] = []  # nothing left to skip in this two-job run; the type check is below
    assert_same_shape(example, out)
    assert isinstance(out["skipped"], list)


def test_errors_match_contract():
    out = handler.handler({"id": "e", "input": {"action": "run_batch", "jobs": []}})
    assert_same_shape(load("error.response.json"), out)


# --- browsing saved outputs (never starts ComfyUI) --------------------------------


class NoComfy(ComfyClient):
    """Fails the test if anything tries to reach or start ComfyUI."""

    def __init__(self):
        super().__init__("http://127.0.0.1:9")

    def ready(self):
        raise AssertionError("browsing must not touch ComfyUI")


def make_outputs(root: Path) -> None:
    from PIL import Image

    for rel in ("run-a/img_01_v2.png", "run-a/img_02_v2.png", "run-a/img_03.png", "run-b/x_v2.png", "run-b/y.png"):
        p = root / "outputs" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 48), (90, 120, 150)).save(p)


def test_list_outputs_matches_contract(tmp_path):
    make_outputs(tmp_path)
    for name in ("runs", "files"):
        out = dispatch(load(f"list_outputs.{name}.request.json"), client=NoComfy(), volume_root=tmp_path)
        assert_same_shape(load(f"list_outputs.{name}.response.json"), out)


def test_fetch_batch_matches_contract(tmp_path):
    make_outputs(tmp_path)
    out = dispatch(load("fetch_batch.request.json"), client=NoComfy(), volume_root=tmp_path)
    assert_same_shape(load("fetch_batch.response.json"), out)
    assert out["errors"] == [{"file": "run-a/missing.png", "error": "not found"}]
