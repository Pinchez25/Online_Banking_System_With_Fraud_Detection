import numpy as np
import pandas as pd
import pytest
import redis

from bank.models import Transaction
from bank.services.onboarding import approve_kyc
from events.contracts import TransactionRequested
from fraud.features import MODEL_FEATURES
from fraud.profiles import ProfileStore
from fraud.registry import ActiveModelProvider
from fraud.services import rebuild_profiles
from tests.factories import CustomerFactory, FraudModelVersionFactory, TransactionFactory

pytestmark = pytest.mark.django_db


def provider():
    return ActiveModelProvider(ttl_seconds=0)()


def test_relative_artifact_paths_resolve_against_the_artifacts_dir(artifacts, active_model):
    version = active_model(0.75)
    loaded = provider()
    assert version.artifact_file == artifacts / "runs/r1/model.joblib"
    assert loaded.version == version
    assert loaded.predict(pd.DataFrame(np.zeros((1, len(MODEL_FEATURES))), columns=list(MODEL_FEATURES))) == 0.75


def test_a_missing_artifact_falls_back_to_rules_only(artifacts):
    FraudModelVersionFactory(artifact_path="runs/missing/model.joblib")
    assert provider() is None


def test_no_active_model_means_rules_only():
    FraudModelVersionFactory(is_active=False)
    assert provider() is None


def test_recording_an_event_twice_is_a_no_op(profile_redis):
    store = ProfileStore(profile_redis)
    event = TransactionRequested(transaction_id="1", reference="R", type="W", amount=100.0, account_id="a",
                                 sender_balance=0.0, occurred_at="2026-11-02T10:00:00")
    assert store.record(event, 1.0) is True
    assert store.record(event, 1.0) is False
    assert profile_redis.hget("fp:a", "out_n") == "1"


def test_profiles_are_rebuilt_from_the_ledger_skipping_what_was_never_let_through(profile_redis):
    account = approve_kyc(CustomerFactory(pending=True).kyc)
    TransactionFactory.create_batch(3, account=account, type="W", status=Transaction.Status.APPROVED)
    for status in (Transaction.Status.REJECTED, Transaction.Status.AWAITING_CO_HOLDER, Transaction.Status.CANCELLED):
        TransactionFactory(account=account, type="W", status=status, requested_by=account.primary_holder())
    assert rebuild_profiles(ProfileStore(profile_redis)) == 3
    assert profile_redis.hget(f"fp:{account.pk}", "out_n") == "3"


def test_an_update_that_fails_leaves_the_event_unrecorded(profile_redis, monkeypatch):
    store = ProfileStore(profile_redis)
    event = TransactionRequested(transaction_id="1", reference="R", type="W", amount=100.0, account_id="a",
                                 sender_balance=0.0, occurred_at="2026-11-02T10:00:00")
    execute, calls = redis.client.Pipeline.execute, []

    def fail_once(pipe, *args, **kwargs):
        calls.append(pipe)
        if len(calls) == 1:
            raise redis.ConnectionError("Redis went away")
        return execute(pipe, *args, **kwargs)

    monkeypatch.setattr(redis.client.Pipeline, "execute", fail_once)
    with pytest.raises(redis.ConnectionError):
        store.record(event, 1.0)
    assert store.record(event, 1.0) is True
    assert profile_redis.hget("fp:a", "out_n") == "1"
