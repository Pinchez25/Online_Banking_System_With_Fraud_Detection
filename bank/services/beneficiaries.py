from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from bank.models import BankAccount, Beneficiary


class BeneficiaryError(Exception):
    pass


def find_payee(account_number: str, *, owner=None) -> BankAccount:
    """The open account behind `account_number`. A beneficiary may not be one of the `owner`'s own accounts."""
    payee = (BankAccount.objects.open().filter(number=account_number.replace(" ", ""))
             .only("id", "number", "type", "balance", "status").first())
    if payee is None:
        raise BeneficiaryError(_("No open account has this account number."))
    if owner is not None and payee.holdings.filter(customer_id=owner.pk).exists():
        raise BeneficiaryError(_("This is one of your own accounts."))
    return payee


def payee_name(account: BankAccount) -> str:
    return account.holder_names


def add_beneficiary(*, owner, account_number: str, nickname: str) -> Beneficiary:
    payee = find_payee(account_number, owner=owner)
    try:
        with transaction.atomic():
            return Beneficiary.objects.create(owner=owner, recipient=payee, nickname=nickname.strip())
    except IntegrityError:
        raise BeneficiaryError(_("This account is already one of your beneficiaries.")) from None


def remove_beneficiary(*, owner, beneficiary_id) -> int:
    deleted, _ = Beneficiary.objects.filter(pk=beneficiary_id, owner_id=owner.pk).delete()
    return deleted


def mark_used(*, owner_id, recipient_id) -> None:
    Beneficiary.objects.filter(owner_id=owner_id, recipient_id=recipient_id).update(last_used_at=timezone.now())
