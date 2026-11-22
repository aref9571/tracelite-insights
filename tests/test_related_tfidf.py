import numpy as np
import pytest

from insights.related.tfidf import similarity_matrix

DATABASE_DOCUMENT = (
    "psql exception connection to <host> refused after <duration> order repository save"
)
FIXTURE_DOCUMENTS = [
    DATABASE_DOCUMENT,
    "sql transient connection exception connection is not available payment repository find",
    "illegal state exception cart is empty cart service checkout",
    "number format exception for input string price feed parser parse line",
]


def test_identical_documents_have_similarity_one():
    similarity = similarity_matrix([DATABASE_DOCUMENT, DATABASE_DOCUMENT, FIXTURE_DOCUMENTS[2]])

    assert similarity[0, 1] == pytest.approx(1.0)


def test_every_document_has_similarity_one_with_itself():
    similarity = similarity_matrix(FIXTURE_DOCUMENTS)

    assert np.diag(similarity) == pytest.approx(np.ones(len(FIXTURE_DOCUMENTS)))


def test_unrelated_documents_have_similarity_below_two_tenths():
    similarity = similarity_matrix(FIXTURE_DOCUMENTS)

    for first, second in [(0, 2), (0, 3), (1, 2), (1, 3), (2, 3)]:
        assert similarity[first, second] < 0.2


def test_documents_sharing_words_are_more_similar_than_unrelated_ones():
    similarity = similarity_matrix(FIXTURE_DOCUMENTS)

    assert similarity[0, 1] > similarity[0, 2]
    assert similarity[0, 1] > similarity[0, 3]


def test_similarity_matrix_is_square_and_symmetric():
    similarity = similarity_matrix(FIXTURE_DOCUMENTS)

    assert similarity.shape == (4, 4)
    assert similarity == pytest.approx(similarity.T)


def test_documents_without_shared_words_have_similarity_zero():
    similarity = similarity_matrix(["cart empty", "price feed"])

    assert similarity[0, 1] == 0.0


def test_placeholder_tokens_are_words_of_their_own():
    with_host = similarity_matrix(["refused <host>", "refused <host>", "refused host"])

    assert with_host[0, 1] == pytest.approx(1.0)
    assert with_host[0, 2] < 1.0


def test_bigrams_make_word_order_count():
    similarity = similarity_matrix(["connection refused", "refused connection", "other words"])

    assert 0.0 < similarity[0, 1] < 1.0


def test_no_documents_give_an_empty_matrix():
    assert similarity_matrix([]).shape == (0, 0)
