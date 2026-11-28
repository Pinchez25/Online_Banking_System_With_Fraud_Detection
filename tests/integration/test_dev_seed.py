import pytest
from django.core.management import CommandError, call_command

from accounts.models import Account
from bank.management.commands.seed_dev_data import PASSWORD as SEED_PASSWORD
from bank.models import Beneficiary, Transaction
from bank.services.statements import balance_at

pytestmark = pytest.mark.django_db
USERNAMES = ["amina", "juma", "wanjiku", "kamau", "zawadi"]


@pytest.fixture
def debug(settings):
    settings.DEBUG = True


def seeded():
    return {a.username: a for a in Account.objects.filter(username__in=USERNAMES)}


def test_seeds_five_customers_with_accounts_cards_and_payees(debug):
    call_command("seed_dev_data")
    accounts = seeded()
    assert sorted(accounts) == sorted(USERNAMES)
    assert accounts["zawadi"].status == Account.Status.PENDING and not accounts["zawadi"].cards.exists()
    for name in ("amina", "juma", "wanjiku", "kamau"):
        account = accounts[name]
        assert account.status == Account.Status.ACTIVE and account.cards.count() == 1
        assert account.check_password(SEED_PASSWORD)
    assert Beneficiary.objects.filter(owner=accounts["amina"]).count() == 2


def test_opening_balances_are_in_the_ledger(debug):
    call_command("seed_dev_data")
    amina = seeded()["amina"]
    deposit = Transaction.objects.get(account=amina)
    assert (deposit.status, deposit.amount) == (Transaction.Status.APPROVED, amina.bank_balances)
    assert balance_at(amina, deposit.approved_at.replace(year=2000)) == 0


def test_seeding_is_idempotent(debug, capsys):
    call_command("seed_dev_data")
    call_command("seed_dev_data")
    assert "already present" in capsys.readouterr().out
    assert Account.objects.filter(username__in=USERNAMES).count() == 5
    assert Transaction.objects.count() == 4


def test_refuses_without_debug_unless_forced(settings):
    settings.DEBUG = False
    with pytest.raises(CommandError, match="DEBUG off"):
        call_command("seed_dev_data")
    call_command("seed_dev_data", "--force")
    assert len(seeded()) == 5
