import pytest
from django.core.management import CommandError, call_command

from accounts.models import KYC, User
from bank.management.commands.seed_dev_data import PASSWORD as SEED_PASSWORD
from bank.models import AccountRequest, BankAccount, Beneficiary, Transaction
from bank.services.statements import balance_at

pytestmark = pytest.mark.django_db
USERNAMES = ["amina", "juma", "wanjiku", "kamau", "zawadi"]


@pytest.fixture
def debug(settings):
    settings.DEBUG = True


def seeded():
    return {c.username: c for c in User.objects.filter(username__in=USERNAMES)}


def test_seeds_five_customers_with_accounts_cards_and_payees(debug):
    call_command("seed_dev_data")
    customers = seeded()
    assert sorted(customers) == sorted(USERNAMES)
    zawadi = customers["zawadi"]
    assert zawadi.kyc_status == KYC.Status.SUBMITTED and not zawadi.bank_accounts.exists()
    for name in ("amina", "juma", "wanjiku", "kamau"):
        customer = customers[name]
        assert customer.is_verified and customer.cards.count() == 1
        assert customer.check_password(SEED_PASSWORD)
    assert sorted(customers["amina"].bank_accounts.values_list("type", flat=True)) == ["current", "savings"]
    assert Beneficiary.objects.filter(owner=customers["amina"]).count() == 2
    joint = AccountRequest.objects.get()
    assert (joint.requested_by, joint.co_holder, joint.status) == (
        customers["juma"], customers["wanjiku"], AccountRequest.Status.UNDER_REVIEW)


def test_opening_balances_are_in_the_ledger(debug):
    call_command("seed_dev_data")
    savings = BankAccount.objects.held_by(seeded()["amina"]).get(type=BankAccount.Type.SAVINGS)
    deposit = Transaction.objects.get(account=savings)
    assert (deposit.status, deposit.amount) == (Transaction.Status.APPROVED, savings.balance)
    assert balance_at(savings, deposit.approved_at.replace(year=2000)) == 0


def test_seeding_is_idempotent(debug, capsys):
    call_command("seed_dev_data")
    call_command("seed_dev_data")
    assert "already present" in capsys.readouterr().out
    assert User.objects.filter(username__in=USERNAMES).count() == 5
    assert Transaction.objects.count() == 5


def test_refuses_without_debug_unless_forced(settings):
    settings.DEBUG = False
    with pytest.raises(CommandError, match="DEBUG off"):
        call_command("seed_dev_data")
    call_command("seed_dev_data", "--force")
    assert len(seeded()) == 5
