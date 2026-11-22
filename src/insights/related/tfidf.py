from collections.abc import Sequence

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

METHOD = "tfidf"


def similarity_matrix(documents: Sequence[str]) -> np.ndarray:
    if not documents:
        return np.zeros((0, 0))
    vectorizer = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, token_pattern=r"\S+")
    vectors = vectorizer.fit_transform(documents)
    return cosine_similarity(vectors)
