import numpy as np
import pytest

from fraud.training.trainer import THRESHOLD_GAP, choose_thresholds


def test_review_sits_below_block_on_an_ordinary_model():
    y = np.array([0] * 90 + [1] * 10)
    proba = np.concatenate([np.linspace(0.0, 0.6, 90), np.linspace(0.4, 0.99, 10)])
    review, block = choose_thresholds(y, proba)
    assert 0 < review < block < 1


@pytest.mark.parametrize("fraud_score", [0.5, 0.9996, 1.0])
def test_a_perfectly_separating_model_still_gets_a_review_band(fraud_score):
    y = np.array([0] * 50 + [1] * 5)
    proba = np.concatenate([np.full(50, 0.01), np.full(5, fraud_score)])
    review, block = choose_thresholds(y, proba)
    assert 0 < review < block <= 1 - THRESHOLD_GAP
    assert block - review >= THRESHOLD_GAP - 1e-12


def test_without_a_confident_threshold_blocking_is_near_certainty_only():
    y = np.array([0, 1] * 20)
    proba = np.full(40, 0.5)
    review, block = choose_thresholds(y, proba)
    assert review < block == 1 - THRESHOLD_GAP
