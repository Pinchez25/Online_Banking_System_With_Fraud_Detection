from decimal import Decimal

import factory

from accounts.models import User
from bank.ledger import TransactionType
from bank.models import AccountHolder, BankAccount, Beneficiary, Notification, Transaction
from bank.services.onboarding import issue_card
from events.models import OutboxEvent
from fraud.features import MODEL_FEATURES
from fraud.models import FraudModelVersion, RiskAssessment

PASSWORD = "pw-123456"


class BankAccountFactory(factory.django.DjangoModelFactory):
    """An open bank account held by `holder` (a new customer unless given), with an active debit card."""

    class Meta:
        model = BankAccount
        skip_postgeneration_save = True

    number = factory.Sequence(lambda n: f"01{n:010d}")
    type = BankAccount.Type.SAVINGS
    balance = Decimal("0")

    @factory.post_generation
    def holder(obj, create, extracted, **kwargs):
        if create:
            AccountHolder.objects.create(account=obj, customer=extracted or CustomerFactory(account=False, **kwargs))

    @factory.post_generation
    def card(obj, create, extracted, **kwargs):
        if create and extracted is not False:
            issue_card(obj, obj.primary_holder())


class CustomerFactory(factory.django.DjangoModelFactory):
    """An approved customer with one open bank account (pass account=False for none, or
    account__balance=... to fund it)."""

    class Meta:
        model = User
        skip_postgeneration_save = True

    class Params:
        pending = factory.Trait(status=User.Status.PENDING, account=False)
        staff = factory.Trait(is_staff=True, is_superuser=True, account=False)

    username = factory.Sequence(lambda n: f"user{n}")
    email = factory.LazyAttribute(lambda o: f"{o.username}@example.com")
    first_name = factory.Faker("first_name")
    last_name = factory.Faker("last_name")
    national_id = factory.Sequence(lambda n: 70_000_000 + n)
    status = User.Status.ACTIVE

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        return model_class.objects.create_user(*args, password=PASSWORD, **kwargs)

    @factory.post_generation
    def account(obj, create, extracted, **kwargs):
        if create and extracted is not False:
            BankAccountFactory(holder=obj, **kwargs)


def account_of(customer) -> BankAccount:
    """The customer's only bank account."""
    return BankAccount.objects.held_by(customer).get()


class TransactionFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Transaction

    class Params:
        transfer = factory.Trait(type=TransactionType.TRANSFER, recipient=factory.SubFactory(BankAccountFactory))

    account = factory.SubFactory(BankAccountFactory)
    type = TransactionType.DEPOSIT
    amount = Decimal("100")
    status = Transaction.Status.PENDING


class NotificationFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Notification

    recipient = factory.SubFactory(CustomerFactory, account=False)
    kind = Notification.Kind.ALERT
    title = factory.Faker("sentence", nb_words=3)
    body = factory.Faker("sentence")


class BeneficiaryFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Beneficiary

    owner = factory.SubFactory(CustomerFactory)
    recipient = factory.SubFactory(BankAccountFactory)
    nickname = factory.Faker("first_name")


class FraudModelVersionFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = FraudModelVersion

    version = factory.Sequence(lambda n: f"v{n}")
    name = "hgb"
    artifact_path = factory.LazyAttribute(lambda o: f"runs/{o.version}/model.joblib")
    feature_columns = list(MODEL_FEATURES)
    review_threshold = 0.3
    block_threshold = 0.8
    metrics = factory.LazyFunction(lambda: {"test": {"pr_auc": 0.98, "recall": 0.9, "precision": 0.95}})
    is_active = True


class RiskAssessmentFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = RiskAssessment

    transaction = factory.SubFactory(TransactionFactory)
    decision = RiskAssessment.Decision.REVIEW
    risk_score = 0.61
    rules_score = 0.61
    reasons = factory.LazyFunction(lambda: [{"code": "account_drain", "weight": 0.4, "detail": "moves 95% of the balance"}])


class OutboxEventFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = OutboxEvent

    topic = "t"
    key = factory.Sequence(str)
    payload = factory.Sequence(lambda n: {"n": n})
