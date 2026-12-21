"""Batch local sentence embeddings. Never cache private text across watches."""

import os
import threading
from functools import lru_cache
from pathlib import Path

_lock = threading.Lock()


@lru_cache(maxsize=1)
def encoder(folder):
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=128)
    tokenizer.enable_padding()
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.enable_cpu_mem_arena = False
    return tokenizer, ort.InferenceSession(
        str(folder / "model_quantized.onnx"), options, providers=["CPUExecutionProvider"]
    )


def similarities(job, texts):
    if not texts or not os.getenv("BUD_ENCODER"):
        return {}
    import numpy as np

    topic = job["objective"]
    context = job.get("context") or ""
    inputs = [topic, context or topic, *texts]
    vectors = []
    with _lock:
        tokenizer, session = encoder(Path(os.environ["BUD_ENCODER"]))
        for start in range(0, len(inputs), 4):
            batch = tokenizer.encode_batch(inputs[start : start + 4])
            feeds = {
                key: np.array([getattr(row, attr) for row in batch], dtype=np.int64)
                for key, attr in (
                    ("input_ids", "ids"),
                    ("attention_mask", "attention_mask"),
                    ("token_type_ids", "type_ids"),
                )
            }
            hidden = session.run(None, feeds)[0]
            pooled = (hidden * feeds["attention_mask"][:, :, None]).sum(axis=1)
            vectors.extend(pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-9))
    return {
        text: float(vec @ vectors[0]) * 0.62 + float(vec @ vectors[1]) * 0.38
        for text, vec in zip(texts, vectors[2:], strict=True)
    }
