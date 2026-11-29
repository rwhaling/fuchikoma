# fuchikoma-image: Runpod Serverless GPU wrapper around official Runpod ComfyUI.
# Build for linux/amd64:
#   docker build --platform linux/amd64 -t ghcr.io/<owner>/fuchikoma-image:dev image-worker/
FROM runpod/comfyui:1.3.3-comfyuiv0.30.0-cuda13.0

ARG IMAGE_REVISION=dev
ENV PYTHONUNBUFFERED=1 \
    IMAGE_REVISION=${IMAGE_REVISION} \
    VOLUME_ROOT=/runpod-volume \
    EXTRA_MODEL_PATHS_CONFIG=/app/extra_model_paths.yaml

WORKDIR /app
COPY requirements.txt /app/requirements.txt

# Isolated venv for the Serverless handler so we never touch ComfyUI's Torch/CUDA env.
RUN python3 -m venv /opt/fuchikoma-venv \
    && /opt/fuchikoma-venv/bin/pip install --no-cache-dir -r /app/requirements.txt

# Detect where the base image keeps ComfyUI and its Python at build time.
RUN /opt/fuchikoma-venv/bin/python - <<'EOF'
import json, os, shutil
from pathlib import Path

candidates = [
    Path("/opt/comfyui-baked/ComfyUI"),
    Path("/opt/comfyui-baked"),
    Path("/runpod-slim/ComfyUI"),
    Path("/comfyui"),
    Path("/workspace/runpod-slim/ComfyUI"),
    Path("/opt/ComfyUI"),
]
comfy_dir = next((p for p in candidates if (p / "main.py").exists()), None)
if comfy_dir is None:
    for root in ("/opt", "/runpod-slim", "/workspace", "/root"):
        if not os.path.isdir(root):
            continue
        for dp, _, fns in os.walk(root):
            if "main.py" in fns and "nodes.py" in fns:
                comfy_dir = Path(dp)
                break
        if comfy_dir:
            break
if comfy_dir is None:
    raise SystemExit("ERROR: could not find ComfyUI main.py in base image")

py_candidates = [
    comfy_dir / ".venv/bin/python",
    comfy_dir / "venv/bin/python",
    Path("/usr/bin/python3.12"),
    Path(shutil.which("python3") or "/usr/bin/python3"),
]
py_bin = next((str(p) for p in py_candidates if p.exists()), "/usr/bin/python3")
Path("/app/comfy_paths.json").write_text(
    json.dumps({"comfy_dir": str(comfy_dir), "python_bin": py_bin}, indent=2)
)
print("Detected ComfyUI:", comfy_dir, "python:", py_bin)
EOF

COPY extra_model_paths.yaml /app/extra_model_paths.yaml
COPY comfy_client.py /app/comfy_client.py
COPY handler.py /app/handler.py

ENTRYPOINT []
CMD ["/opt/fuchikoma-venv/bin/python", "-u", "/app/handler.py"]
