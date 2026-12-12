import json
from pathlib import Path
from threading import Lock

from fastapi import HTTPException
from fastembed import TextEmbedding

MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MODEL_CACHE = Path(__file__).resolve().parents[1] / ".seekdb" / "models"
_model: TextEmbedding | None = None
_model_lock = Lock()


def embedding_model() -> TextEmbedding:
    global _model
    with _model_lock:
        if _model is None:
            _model = TextEmbedding(model_name=MODEL_NAME, cache_dir=str(MODEL_CACHE), threads=2)
        return _model


def embed_texts(texts: list[str]) -> list[str]:
    if not texts:
        return []
    try:
        vectors = [
            json.dumps(vector.tolist(), separators=(",", ":"), allow_nan=False)
            for vector in embedding_model().embed(texts, batch_size=32)
        ]
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="本机向量模型暂不可用，请检查模型缓存") from exc
    if len(vectors) != len(texts):
        raise HTTPException(status_code=503, detail="本机向量模型返回了不完整的结果")
    return vectors
