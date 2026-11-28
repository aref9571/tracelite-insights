import sys
from importlib.util import find_spec
from types import ModuleType

import numpy as np
import pytest

from insights.related import embeddings
from insights.related.embeddings import (
    INSTALL_COMMAND,
    MODEL_NAME,
    EmbeddingError,
    load_model,
    similarity_matrix,
)

EXTRA_MISSING = find_spec("sentence_transformers") is None


class FixedEncoder:
    def __init__(self, vectors):
        self.vectors = vectors
        self.calls = []

    def encode(self, sentences):
        self.calls.append(sentences)
        return [self.vectors[sentence] for sentence in sentences]


def fake_sentence_transformers(model_class):
    module = ModuleType("sentence_transformers")
    module.SentenceTransformer = model_class
    return module


def test_missing_package_raises_an_error_with_the_install_command(monkeypatch):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)

    with pytest.raises(EmbeddingError, match="optional extra") as raised:
        load_model()

    assert INSTALL_COMMAND in str(raised.value)
    assert isinstance(raised.value.__cause__, ImportError)


def test_install_command_names_the_embeddings_extra():
    assert INSTALL_COMMAND == 'pip install -e ".[embeddings]"'


def test_load_model_builds_the_named_model(monkeypatch):
    class RecordingModel:
        def __init__(self, name):
            self.name = name

    monkeypatch.setitem(
        sys.modules, "sentence_transformers", fake_sentence_transformers(RecordingModel)
    )

    assert load_model().name == MODEL_NAME
    assert load_model("other-model").name == "other-model"


def test_model_that_cannot_be_loaded_raises_an_error_with_the_model_name(monkeypatch):
    class UnreachableModel:
        def __init__(self, name):
            raise OSError("no connection to the model hub")

    monkeypatch.setitem(
        sys.modules, "sentence_transformers", fake_sentence_transformers(UnreachableModel)
    )

    with pytest.raises(EmbeddingError) as raised:
        load_model("missing-model")

    assert str(raised.value) == (
        "could not load the model missing-model: no connection to the model hub"
    )


def test_default_model_is_the_small_minilm_model():
    assert MODEL_NAME == "sentence-transformers/all-MiniLM-L6-v2"
    assert embeddings.METHOD == "embeddings"


def test_similarity_is_the_cosine_of_the_encoded_vectors():
    encoder = FixedEncoder({"a": [1.0, 0.0], "b": [2.0, 0.0], "c": [0.0, 3.0], "d": [1.0, 1.0]})

    similarity = similarity_matrix(["a", "b", "c", "d"], encoder)

    assert similarity.shape == (4, 4)
    assert similarity[0, 1] == pytest.approx(1.0)
    assert similarity[0, 2] == pytest.approx(0.0)
    assert similarity[0, 3] == pytest.approx(np.sqrt(0.5))
    assert similarity == pytest.approx(similarity.T)


def test_opposite_vectors_have_similarity_minus_one():
    encoder = FixedEncoder({"up": [0.0, 1.0], "down": [0.0, -1.0]})

    similarity = similarity_matrix(["up", "down"], encoder)

    assert similarity[0, 1] == pytest.approx(-1.0)


def test_all_documents_are_encoded_in_one_call_in_order():
    encoder = FixedEncoder({"a": [1.0, 0.0], "b": [0.0, 1.0]})

    similarity_matrix(("b", "a"), encoder)

    assert encoder.calls == [["b", "a"]]


def test_no_documents_give_an_empty_matrix_without_encoding():
    encoder = FixedEncoder({})

    assert similarity_matrix([], encoder).shape == (0, 0)
    assert encoder.calls == []


@pytest.mark.skipif(EXTRA_MISSING, reason="the optional embeddings extra is not installed")
def test_real_model_finds_related_documents_more_similar_than_unrelated_ones():
    documents = [
        "psql exception connection to <host> refused after <duration>",
        "psql exception connection to <host> refused after <duration>",
        "sql transient connection exception connection is not available",
        "number format exception for input string price feed parser",
    ]

    similarity = similarity_matrix(documents, load_model())

    assert similarity[0, 1] == pytest.approx(1.0, abs=1e-5)
    assert similarity[0, 2] > similarity[0, 3]
