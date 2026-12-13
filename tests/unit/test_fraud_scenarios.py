"""Common fraud patterns, and ordinary banking, scored by the risk engine without a model: the rules alone
must catch every fraud pattern and leave ordinary banking alone. The trained model only adds to this."""
import itertools
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from events.contracts import TransactionRequested
from fraud.engine import RiskEngine
from fraud.profiles import ProfileStore

EAT = timezone(timedelta(hours=3))
NOW = datetime(2026, 12, 10, 14, 0, tzinfo=EAT)


class World:
    """Accounts with balances, a profile store fed with their history, and an engine to score the next payment."""

    def __init__(self, store):
        self.engine = RiskEngine(store=store, model_provider=lambda: None)
        self.balances = {}
        self.ids = itertools.count()

    def account(self, balance=0):
        account = str(uuid.uuid4())
        self.balances[account] = balance
        return account

    def event(self, account, kind, amount, at, recipient=None):
        return TransactionRequested(
            transaction_id=str(uuid.uuid4()), reference=f"R{next(self.ids)}", type=kind, amount=float(amount),
            account_id=account, sender_balance=float(self.balances[account]), occurred_at=at.isoformat(),
            recipient_id=recipient, recipient_balance=None if recipient is None else float(self.balances[recipient]))

    def happen(self, account, kind, amount, at, recipient=None):
        event = self.event(account, kind, amount, at, recipient)
        self.engine.store.record(event, event.occurred.timestamp())
        if kind == "D":
            self.balances[account] += amount
        else:
            self.balances[account] -= amount
            if recipient:
                self.balances[recipient] += amount

    def score(self, account, kind, amount, at, recipient=None):
        return self.engine.assess(self.event(account, kind, amount, at, recipient))


def ordinary_life(world, account, months=3, salary=80_000, rent=25_000, landlord=None, shop=None):
    """Salary in, rent to the landlord, a few shop payments and a cash withdrawal each month."""
    start = NOW - timedelta(days=30 * months)
    for month in range(months):
        day = start + timedelta(days=30 * month)
        world.happen(account, "D", salary, day.replace(hour=9))
        world.happen(account, "T", rent, (day + timedelta(days=1)).replace(hour=10), landlord)
        for week in range(4):
            world.happen(account, "T", 2_500 + 300 * week, (day + timedelta(days=2 + 7 * week)).replace(hour=18), shop)
        world.happen(account, "W", 6_000, (day + timedelta(days=12)).replace(hour=13))


def account_takeover_drain(w):
    victim, landlord, shop, thief = w.account(), w.account(), w.account(), w.account()
    ordinary_life(w, victim, landlord=landlord, shop=shop)
    return w.score(victim, "T", w.balances[victim], NOW.replace(hour=3), thief)


def takeover_split_into_parts(w):
    victim, landlord, shop, thief = w.account(), w.account(), w.account(), w.account()
    ordinary_life(w, victim, landlord=landlord, shop=shop)
    part = w.balances[victim] * 0.3
    for minutes in (0, 10):
        w.happen(victim, "T", part, NOW + timedelta(minutes=minutes), thief)
    return w.score(victim, "T", part, NOW + timedelta(minutes=20), thief)


def mule_cash_out(w):
    mule, scammer_victim = w.account(1_000), w.account(500_000)
    w.happen(scammer_victim, "T", 300_000, NOW - timedelta(hours=2), mule)
    return w.score(mule, "W", 300_000, NOW)


def mule_forwarding(w):
    mule, boss = w.account(500), w.account()
    for i in range(4):
        w.happen(w.account(200_000), "T", 45_000, NOW - timedelta(hours=6 - i), mule)
    return w.score(mule, "T", 180_000, NOW, boss)


def paying_a_mule_collector(w):
    payer, landlord, shop, collector = w.account(), w.account(), w.account(), w.account()
    ordinary_life(w, payer, landlord=landlord, shop=shop)
    for i in range(12):
        w.happen(w.account(50_000), "T", 9_000, NOW - timedelta(hours=10 - i * 0.5), collector)
    return w.score(payer, "T", 9_000, NOW, collector)


def velocity_burst(w):
    victim, landlord, shop = w.account(), w.account(), w.account()
    ordinary_life(w, victim, landlord=landlord, shop=shop)
    for i in range(6):
        w.happen(victim, "T", 1_000, NOW + timedelta(minutes=5 * i), w.account())
    return w.score(victim, "T", 1_000, NOW + timedelta(minutes=35), w.account())


def fan_out_to_new_payees(w):
    victim, landlord, shop = w.account(), w.account(), w.account()
    ordinary_life(w, victim, landlord=landlord, shop=shop)
    for i in range(4):
        w.happen(victim, "T", 8_000, NOW + timedelta(hours=i * 1.5), w.account())
    return w.score(victim, "T", 8_000, NOW + timedelta(hours=7), w.account())


def dormant_account_wakes_up(w):
    sleeper, landlord, shop = w.account(), w.account(), w.account()
    ordinary_life(w, sleeper, months=2, landlord=landlord, shop=shop)
    w.balances[sleeper] += 400_000
    later = NOW + timedelta(days=200)
    return w.score(sleeper, "W", 150_000, later)


def amount_spike_to_known_payee(w):
    victim, landlord, shop = w.account(), w.account(), w.account()
    ordinary_life(w, victim, landlord=landlord, shop=shop)
    w.balances[victim] += 900_000
    return w.score(victim, "T", 400_000, NOW, shop)


def structuring_deposits(w):
    smurf = w.account(2_000)
    for i in range(3):
        w.happen(smurf, "D", 300_000, NOW - timedelta(hours=10 - i))
    return w.score(smurf, "D", 300_000, NOW)


def new_account_big_first_transfer(w):
    fresh, stranger = w.account(), w.account()
    w.happen(fresh, "D", 450_000, NOW - timedelta(hours=1))
    return w.score(fresh, "T", 440_000, NOW, stranger)


def normal_rent(w):
    tenant, landlord, shop = w.account(), w.account(), w.account()
    ordinary_life(w, tenant, landlord=landlord, shop=shop)
    w.happen(tenant, "D", 80_000, NOW - timedelta(days=1))
    return w.score(tenant, "T", 25_000, NOW, landlord)


def normal_small_new_payee(w):
    person, landlord, shop = w.account(), w.account(), w.account()
    ordinary_life(w, person, landlord=landlord, shop=shop)
    return w.score(person, "T", 3_000, NOW, w.account())


def normal_cash_withdrawal(w):
    person, landlord, shop = w.account(), w.account(), w.account()
    ordinary_life(w, person, landlord=landlord, shop=shop)
    return w.score(person, "W", 6_000, NOW)


def normal_salary_deposit(w):
    person, landlord, shop = w.account(), w.account(), w.account()
    ordinary_life(w, person, landlord=landlord, shop=shop)
    return w.score(person, "D", 80_000, NOW)


def normal_savings_move(w):
    person, landlord, shop, own_savings = w.account(), w.account(), w.account(), w.account()
    ordinary_life(w, person, landlord=landlord, shop=shop)
    w.happen(person, "D", 80_000, NOW - timedelta(hours=3))
    return w.score(person, "T", 20_000, NOW, own_savings)


FRAUD = [account_takeover_drain, takeover_split_into_parts, mule_cash_out, mule_forwarding, paying_a_mule_collector,
         velocity_burst, fan_out_to_new_payees, dormant_account_wakes_up, amount_spike_to_known_payee,
         structuring_deposits, new_account_big_first_transfer]
ORDINARY = [normal_rent, normal_small_new_payee, normal_cash_withdrawal, normal_salary_deposit, normal_savings_move]


@pytest.mark.parametrize("scenario", FRAUD, ids=lambda scenario: scenario.__name__)
def test_common_fraud_is_never_simply_allowed(profile_redis, scenario):
    assessment = scenario(World(ProfileStore(profile_redis)))
    assert assessment.decision != "allow", assessment


@pytest.mark.parametrize("scenario", ORDINARY, ids=lambda scenario: scenario.__name__)
def test_ordinary_banking_is_allowed_without_a_reason(profile_redis, scenario):
    assessment = scenario(World(ProfileStore(profile_redis)))
    assert (assessment.decision, assessment.hits) == ("allow", [])
