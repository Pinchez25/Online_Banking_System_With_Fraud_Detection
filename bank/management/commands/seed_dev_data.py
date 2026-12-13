from dataclasses import dataclass
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import User
from bank import simulation
from bank.ledger import TransactionType
from bank.models import AccountHolder, BankAccount, Beneficiary, Transaction
from bank.products import Mandate
from bank.services.account_closure import request_closure
from bank.services.account_requests import request_account, respond_to_invitation
from bank.services.cards import request_card
from bank.services.onboarding import open_bank_account
from bank.services.transactions import request_transaction
from loans.services import apply_for_loan

PASSWORD = "Passw0rd!dev"


@dataclass(frozen=True)
class SeedUser:
    username: str
    first_name: str
    last_name: str
    id_number: str
    balance: str = "0"
    open: bool = True
    current_balance: str | None = None


USERS = (
    SeedUser("amina", "Amina", "Otieno", "30100001", "250000", current_balance="40000"),
    SeedUser("juma", "Juma", "Bakari", "30100002", "120000"),
    SeedUser("wanjiku", "Wanjiku", "Mwangi", "30100003", "80000"),
    SeedUser("kamau", "Kamau", "Njoroge", "30100004", "15000"),
    SeedUser("zawadi", "Zawadi", "Achieng", "30100005", open=False),
)
BENEFICIARIES = (("amina", "juma"), ("amina", "wanjiku"), ("juma", "amina"))
JOINT_REQUEST = ("juma", "wanjiku")
# Amina and Kamau share savings that either signs for up to 20,000; Kamau's loan application and a 30,000
# transfer on it wait for Amina. Wanjiku and Kamau share an empty account Wanjiku asked to close.
JOINT_SAVINGS = ("amina", "kamau", "60000", Decimal("20000"))
JOINT_LOAN = ("kamau", Decimal("50000"), 12, "Solar panels for the house")
JOINT_TRANSFER = ("kamau", "30000", "juma")
JOINT_CLOSURE = ("wanjiku", "kamau")


def _open_joint(primary: User, joint: User, *, mandate=Mandate.EITHER, sole_limit=None) -> BankAccount:
    account = open_bank_account(primary, BankAccount.Type.SAVINGS)
    account.mandate, account.sole_limit = mandate, sole_limit
    account.save(update_fields=["mandate", "sole_limit"])
    AccountHolder.objects.create(account=account, customer=joint, role=AccountHolder.Role.JOINT)
    return account


def _deposit(account: BankAccount, amount: str) -> None:
    account.balance = Decimal(amount)
    account.save(update_fields=["balance"])
    Transaction.objects.create(account=account, type=TransactionType.DEPOSIT, amount=Decimal(amount),
                               status=Transaction.Status.APPROVED, approved_at=timezone.now())


class Command(BaseCommand):
    help = ("Seed development data: five customers (one waiting for KYC review, one with a second account) with "
            "balances, a virtual card and beneficiaries; a joint account request waiting for the bank; joint "
            "savings with a loan application and a transfer waiting for the other holder; and a joint account "
            "waiting for the other holder to agree to close it. Idempotent.")

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Seed even when DEBUG is off.")

    def handle(self, *args, force, **options):
        if not (settings.DEBUG or force):
            raise CommandError("Refusing to seed development data with DEBUG off; pass --force to override.")
        with transaction.atomic():
            created = [user.username for user in USERS if self.ensure(user)]
            customers = {c.username: c for c in User.objects.filter(username__in=[u.username for u in USERS])}
            for owner, payee in BENEFICIARIES:
                Beneficiary.objects.get_or_create(owner=customers[owner],
                                                  recipient=BankAccount.objects.held_by(customers[payee]).first(),
                                                  defaults={"nickname": customers[payee].first_name})
            if created:
                requester, co_holder = (customers[name] for name in JOINT_REQUEST)
                respond_to_invitation(request_account(requester, BankAccount.Type.SAVINGS,
                                                      co_holder_email=co_holder.email), co_holder, accept=True)
                self.seed_joint_accounts(customers)
        if created:
            self.stdout.write(self.style.SUCCESS(f"Seeded {', '.join(created)} (password: {PASSWORD})."))
        else:
            self.stdout.write("Development data already present.")

    @staticmethod
    def seed_joint_accounts(customers: dict[str, User]) -> None:
        primary, joint, balance, sole_limit = JOINT_SAVINGS
        savings = _open_joint(customers[primary], customers[joint], mandate=Mandate.LIMIT, sole_limit=sole_limit)
        _deposit(savings, balance)
        applicant, principal, term_months, purpose = JOINT_LOAN
        apply_for_loan(account=savings, principal=principal, term_months=term_months, purpose=purpose,
                       applied_by=customers[applicant])
        requester, amount, payee = JOINT_TRANSFER
        request_transaction(account=savings, txn_type=TransactionType.TRANSFER, amount=amount,
                            recipient=BankAccount.objects.held_by(customers[payee]).first(),
                            requested_by=customers[requester])

        asked_by, other = JOINT_CLOSURE
        request_closure(_open_joint(customers[asked_by], customers[other]), customers[asked_by])

    @staticmethod
    def ensure(user: SeedUser) -> bool:
        if User.objects.filter(username=user.username).exists():
            return False
        profile = {"first_name": user.first_name, "last_name": user.last_name, "password": PASSWORD, "documents": True,
                   "kyc": {"id_number": user.id_number, "kra_pin": f"A{user.id_number}0Z"}}
        if not user.open:
            simulation.sign_up(user.username, **profile)
            return True
        account = simulation.open_account(user.username, balance=user.balance, **profile)
        request_card(owner=account.primary_holder(), account_id=account.pk)
        accounts = [(account, user.balance)]
        if user.current_balance is not None:
            current = open_bank_account(User.objects.get(username=user.username), BankAccount.Type.CURRENT)
            current.balance = Decimal(user.current_balance)
            current.save(update_fields=["balance"])
            accounts.append((current, user.current_balance))
        for bank_account, balance in accounts:
            if Decimal(balance):
                Transaction.objects.create(account=bank_account, type=TransactionType.DEPOSIT, amount=Decimal(balance),
                                           status=Transaction.Status.APPROVED, approved_at=timezone.now())
        return True
