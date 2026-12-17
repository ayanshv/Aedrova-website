"""Fetch the pinned Apache-2.0 MiniLM encoder at image build time."""

import hashlib
import os
import time
import urllib.request
from pathlib import Path

BASE = "https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/751bff37182d3f1213fa05d7196b954e230abad9/"
FILES = {
    "onnx/model_quantized.onnx": "afdb6f1a0e45b715d0bb9b11772f032c399babd23bfc31fed1c170afc848bdb1",
    "tokenizer.json": "da0e79933b9ed51798a3ae27893d3c5fa4a201126cef75586296df9b4d2c62a0",
}

if __name__ == "__main__":
    folder = Path(os.environ["BUD_ENCODER"])
    folder.mkdir(parents=True, exist_ok=True)
    for key, expected in FILES.items():
        for attempt in range(3):
            try:
                with urllib.request.urlopen(BASE + key, timeout=60) as source:
                    data = source.read(30_000_000)
                break
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(2)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Invalid encoder artifact")
        (folder / Path(key).name).write_bytes(data)
