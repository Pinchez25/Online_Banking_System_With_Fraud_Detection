import joblib
import numpy as np
import pytest

from fraud.registry import _load_artifact
from tests.factories import FraudModelVersionFactory


class ConstantModel:
    def __init__(self, probability):
        self.probability = probability

    def predict_proba(self, frame):
        return np.tile([1 - self.probability, self.probability], (len(frame), 1))


@pytest.fixture
def artifacts(settings, tmp_path):
    settings.FRAUD = {**settings.FRAUD, "ARTIFACTS_DIR": tmp_path}
    _load_artifact.cache_clear()
    yield tmp_path
    _load_artifact.cache_clear()


@pytest.fixture
def model_artifact(artifacts):
    """Write a model that always predicts `probability`; returns its path relative to the artifacts dir."""
    def write(probability, run="r1"):
        (artifacts / "runs" / run).mkdir(parents=True, exist_ok=True)
        joblib.dump({"model": ConstantModel(probability)}, artifacts / "runs" / run / "model.joblib")
        return f"runs/{run}/model.joblib"
    return write


@pytest.fixture
def active_model(model_artifact):
    def register(probability):
        return FraudModelVersionFactory(artifact_path=model_artifact(probability))
    return register
