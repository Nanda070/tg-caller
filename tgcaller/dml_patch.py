"""Make onnx-asr GigaAM exports run on DirectML.

The exports use Reshape with allowzero=1 (torch.onnx default), which the DirectML provider rejects at run time
("Non-zero status code returned while running Reshape node"). Our shapes never contain a literal 0, so
allowzero=0 means the same thing. We patch a copy of the model once into models/onnx-dml/<model>/ and load it
from there.
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

from .config import ROOT

log = logging.getLogger("tgcall")
OUT = ROOT / "models" / "onnx-dml"


def _hub_dir(model: str, quantization: str | None) -> Path:
    """Download (or find in the HF cache) the model files through onnx-asr's own resolver."""
    import onnx_asr
    from huggingface_hub import constants
    from onnx_asr import model_specs

    onnx_asr.load_model(model, quantization=quantization)  # makes sure the files are downloaded (CPU, no run)
    repo = model_specs._ASR_MODELS[model].repo_id  # noqa: SLF001
    base = Path(constants.HF_HUB_CACHE) / f"models--{repo.replace('/', '--')}"
    rev = (base / "refs" / "main").read_text(encoding="utf-8").strip()
    return base / "snapshots" / rev


def patched_dir(model: str, quantization: str | None = None) -> Path:
    import onnx

    dst = OUT / model
    marker = dst / ".patched"
    if marker.exists():
        return dst
    src = _hub_dir(model, quantization)
    dst.mkdir(parents=True, exist_ok=True)
    n = 0
    for f in src.iterdir():
        if f.suffix != ".onnx":
            shutil.copy2(f, dst / f.name)
            continue
        q = f.name.split(".")[1] if f.name.count(".") > 1 else None  # v4_ctc.int8.onnx -> int8
        if q != quantization or ("rnnt" in model and "rnnt" not in f.name) or ("ctc" in model and "ctc" not in f.name):
            continue
        m = onnx.load(str(f))
        for node in m.graph.node:
            if node.op_type == "Reshape":
                for a in node.attribute:
                    if a.name == "allowzero" and a.i == 1:
                        a.i = 0
                        n += 1
        onnx.save(m, str(dst / f.name))
    marker.write_text(str(n), encoding="utf-8")
    log.info("DirectML: модель %s пропатчена (%d Reshape allowzero) / patched for DirectML", model, n)
    return dst
