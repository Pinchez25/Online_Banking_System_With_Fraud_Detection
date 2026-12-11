from dataclasses import dataclass
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import User
from bank import simulation
from bank.ledger import TransactionType
from bank.models import BankAccount, Beneficiary, Transaction
from bank.services.account_requests import request_account, respond_to_invitation
from bank.services.cards import request_card
from bank.services.onboarding import open_bank_account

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


class Command(BaseCommand):
    help = ("Seed development data: five customers (one waiting for KYC review, one with a second account) with "
            "balances, a virtual card and beneficiaries, and a joint account request waiting for the bank. Idempotent.")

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
        if created:
            self.stdout.write(self.style.SUCCESS(f"Seeded {', '.join(created)} (password: {PASSWORD})."))
        else:
            self.stdout.write("Development data already present.")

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
