from dataclasses import dataclass
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import Account
from bank import simulation
from bank.ledger import TransactionType
from bank.models import Beneficiary, Transaction

PASSWORD = "Passw0rd!dev"


@dataclass(frozen=True)
class SeedUser:
    username: str
    first_name: str
    last_name: str
    national_id: int
    balance: str = "0"
    open: bool = True


USERS = (
    SeedUser("amina", "Amina", "Otieno", 30_100_001, "250000"),
    SeedUser("juma", "Juma", "Bakari", 30_100_002, "120000"),
    SeedUser("wanjiku", "Wanjiku", "Mwangi", 30_100_003, "80000"),
    SeedUser("kamau", "Kamau", "Njoroge", 30_100_004, "15000"),
    SeedUser("zawadi", "Zawadi", "Achieng", 30_100_005, open=False),
)
BENEFICIARIES = (("amina", "juma"), ("amina", "wanjiku"), ("juma", "amina"))


class Command(BaseCommand):
    help = "Seed development data: five customers (one still applying) with balances and beneficiaries. Idempotent."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Seed even when DEBUG is off.")

    def handle(self, *args, force, **options):
        if not (settings.DEBUG or force):
            raise CommandError("Refusing to seed development data with DEBUG off; pass --force to override.")
        with transaction.atomic():
            created = [user.username for user in USERS if self.ensure(user)]
            accounts = {a.username: a for a in Account.objects.filter(username__in=[u.username for u in USERS])}
            for owner, payee in BENEFICIARIES:
                Beneficiary.objects.get_or_create(owner=accounts[owner], recipient=accounts[payee],
                                                  defaults={"nickname": accounts[payee].first_name})
        if created:
            self.stdout.write(self.style.SUCCESS(f"Seeded {', '.join(created)} (password: {PASSWORD})."))
        else:
            self.stdout.write("Development data already present.")

    @staticmethod
    def ensure(user: SeedUser) -> bool:
        if Account.objects.filter(username=user.username).exists():
            return False
        profile = {"first_name": user.first_name, "last_name": user.last_name, "national_id": user.national_id}
        if not user.open:
            Account.objects.create_user(username=user.username, email=f"{user.username}@example.com",
                                        password=PASSWORD, **profile)
            return True
        account = simulation.open_account(user.username, balance=user.balance, password=PASSWORD, **profile)
        if Decimal(user.balance):
            Transaction.objects.create(account=account, type=TransactionType.DEPOSIT, amount=Decimal(user.balance),
                                       status=Transaction.Status.APPROVED, approved_at=timezone.now())
        return True
