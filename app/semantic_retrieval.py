"""Optional CPU inference for vector recall and reranking. Queries stay local."""

from collections import OrderedDict
from contextlib import closing
from hashlib import sha256
import sqlite3
from threading import Lock
from time import monotonic


class SemanticRetrievalError(RuntimeError):
    """An optional local model is unavailable or failed to produce scores."""


def _passage(chunk):
    return f"{chunk['title']}\n{chunk['text']}"


class LocalEmbeddings:
    def __init__(self, model_name, model_cache_dir, cache_path, min_score):
        self.model_name = model_name
        self.model_cache_dir = model_cache_dir
        self.cache_path = cache_path
        self.min_score = min_score
        self.model = None
        self.lock = Lock()
        self.retry_at = 0.0
        self.memory_cache = OrderedDict()

    def _load_model(self):
        if self.model is None:
            from fastembed import TextEmbedding

            self.model = TextEmbedding(
                self.model_name, cache_dir=self.model_cache_dir, threads=2, providers=["CPUExecutionProvider"],
            )
        return self.model

    def _disk_cache(self, passages):
        """Only persist document vectors, keyed by model and exact passage content."""
        if self.cache_path is None:
            return self._cached_vectors(passages)
        import numpy as np

        with closing(sqlite3.connect(self.cache_path, timeout=5)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS passage_vectors (
                model TEXT NOT NULL, content_hash TEXT NOT NULL, vector BLOB NOT NULL,
                PRIMARY KEY (model, content_hash))""")
            hashes = list(passages)
            cached = {}
            for start in range(0, len(hashes), 500):
                batch = hashes[start:start + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = db.execute(
                    f"SELECT content_hash, vector FROM passage_vectors WHERE model=? AND content_hash IN ({placeholders})",
                    (self.model_name, *batch),
                )
                cached.update((key, np.frombuffer(blob, dtype="<f4")) for key, blob in rows)
            missing = {key: passage for key, passage in passages.items() if key not in cached}
            if missing:
                created = self._encode_passages(missing)
                db.executemany(
                    "INSERT OR REPLACE INTO passage_vectors VALUES (?, ?, ?)",
                    ((self.model_name, key, vector.tobytes()) for key, vector in created.items()),
                )
                cached.update(created)
            return cached

    def _cached_vectors(self, passages):
        missing = {key: passage for key, passage in passages.items() if key not in self.memory_cache}
        self.memory_cache.update(self._encode_passages(missing))
        result = {key: self.memory_cache[key] for key in passages}
        for key in result:
            self.memory_cache.move_to_end(key)
        while len(self.memory_cache) > 4096:
            self.memory_cache.popitem(last=False)
        return result

    def _encode_passages(self, passages):
        if not passages:
            return {}
        import numpy as np

        model = self._load_model()
        embed = model.passage_embed if self.model_name.startswith("intfloat/") else model.embed
        return {
            key: np.asarray(vector, dtype="<f4")
            for key, vector in zip(passages, embed(list(passages.values()), batch_size=16), strict=True)
        }

    def _vectors(self, chunks):
        passages = {}
        keys = {}
        for chunk in chunks:
            text = _passage(chunk)
            key = sha256(text.encode("utf-8")).hexdigest()
            passages[key] = text
            keys[chunk["chunk_id"]] = key
        cached = self._disk_cache(passages)
        return {chunk_id: cached[key] for chunk_id, key in keys.items()}

    def prepare(self, chunks):
        """Warm the passage cache before measuring query latency."""
        with self.lock:
            self._vectors(chunks)

    def __call__(self, query, chunks, limit):
        if not chunks:
            return {}
        with self.lock:
            if monotonic() < self.retry_at:
                raise SemanticRetrievalError("本地向量模型暂不可用。")
            try:
                import numpy as np

                model = self._load_model()
                embed = model.query_embed if self.model_name.startswith("intfloat/") else model.embed
                query_vector = next(iter(embed([query])))
                vectors = self._vectors(chunks)
                matrix = np.stack(list(vectors.values()))
                norms = np.linalg.norm(matrix, axis=1) * np.linalg.norm(query_vector)
                scores = np.divide(
                    matrix @ query_vector, norms, out=np.full_like(norms, -np.inf), where=norms > 0,
                )
                ranked = sorted(zip(vectors, scores, strict=True), key=lambda item: (-item[1], item[0]))
                return {key: float(score) for key, score in ranked[:limit] if score >= self.min_score}
            except Exception as exc:
                self.retry_at = monotonic() + 30
                raise SemanticRetrievalError("本地向量模型加载或运行失败。") from exc


class LocalReranker:
    def __init__(self, model_name, model_cache_dir):
        self.model_name = model_name
        self.model_cache_dir = model_cache_dir
        self.model = None
        self.lock = Lock()
        self.retry_at = 0.0

    def _load_model(self):
        if self.model is None:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            self.model = TextCrossEncoder(
                self.model_name, cache_dir=self.model_cache_dir, threads=2, providers=["CPUExecutionProvider"],
            )
        return self.model

    def prepare(self):
        """Load the model before measuring query latency."""
        with self.lock:
            self._load_model()

    def __call__(self, query, chunks):
        with self.lock:
            if monotonic() < self.retry_at:
                raise SemanticRetrievalError("本地重排模型暂不可用。")
            try:
                model = self._load_model()
                scores = model.rerank(query, [_passage(chunk) for chunk in chunks], batch_size=8)
                return {chunk["chunk_id"]: float(score) for chunk, score in zip(chunks, scores, strict=True)}
            except Exception as exc:
                self.retry_at = monotonic() + 30
                raise SemanticRetrievalError("本地重排模型加载或运行失败。") from exc


def build_retrieval_providers(settings, mode=None, *, strict=False, cache_path=None):
    """Construct optional DocumentStore callbacks without downloading models at startup."""
    selected = mode or settings.retrieval_mode
    if selected == "baseline":
        return {}
    if selected not in {"hybrid", "hybrid-rerank"}:
        raise ValueError(f"未知检索模式：{selected}")
    model_cache_dir = str(settings.retrieval_model_cache_dir) if settings.retrieval_model_cache_dir else None
    return {
        "vector_search": LocalEmbeddings(
            settings.retrieval_embedding_model, model_cache_dir, cache_path, settings.retrieval_min_vector_score,
        ),
        "reranker": LocalReranker(settings.retrieval_reranker_model, model_cache_dir) if selected == "hybrid-rerank" else None,
        "strict_retrieval": strict,
    }
