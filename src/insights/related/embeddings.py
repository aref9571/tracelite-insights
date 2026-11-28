from collections.abc import Sequence
from typing import Protocol

import numpy as np
from sklearn.metrics.pairwise import cosine_similarity

METHOD = "embeddings"
MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
INSTALL_COMMAND = 'pip install -e ".[embeddings]"'


class EmbeddingError(Exception):
    pass


class Encoder(Protocol):
    def encode(self, sentences: list[str]) -> np.ndarray: ...


def load_model(name: str = MODEL_NAME) -> Encoder:
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as error:
        raise EmbeddingError(
            f"the embeddings method needs the optional extra; install it with {INSTALL_COMMAND}"
        ) from error
    try:
        return SentenceTransformer(name)
    except OSError as error:
        raise EmbeddingError(f"could not load the model {name}: {error}") from error


def similarity_matrix(documents: Sequence[str], model: Encoder) -> np.ndarray:
    if not documents:
        return np.zeros((0, 0))
    vectors = np.asarray(model.encode(list(documents)))
    return cosine_similarity(vectors)
