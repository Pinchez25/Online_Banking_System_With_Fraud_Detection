from decimal import Decimal

from playwright.sync_api import expect

from accounts.models import KYC
from bank.models import BankAccount, ReversalRequest
from bank.services.approval import approve_transaction
from tests.factories import BankAccountFactory, CustomerFactory, TransactionFactory, account_of


def test_staff_open_an_application_and_the_customer_can_bank(browser, sign_in, transactional_db):
    applicant = CustomerFactory(pending=True)
    staff = CustomerFactory(staff=True)

    admin = sign_in(staff, on=browser.new_page(), path="/admin/login/")
    admin.goto(admin.url.split("/admin")[0] + f"/admin/accounts/kyc/{applicant.kyc.pk}/change/")
    admin.get_by_role("link", name="Approve & open").click()
    admin.get_by_label("Risk rating").select_option("low")
    admin.get_by_role("button", name="Approve & open").click()
    expect(admin.get_by_text("verified; account opened and card issued.")).to_be_visible()

    assert KYC.objects.get(user=applicant).status == KYC.Status.APPROVED
    customer = sign_in(applicant)
    expect(customer.locator(".card__figure", has_text=account_of(applicant).number)).to_be_visible()
    expect(customer.get_by_role("button", name="Deposit")).to_be_enabled()


def test_staff_correct_a_mistaken_deposit_with_a_second_pair_of_eyes(browser, sign_in, transactional_db):
    customer = BankAccountFactory(balance="1000")
    maker, checker = CustomerFactory(staff=True), CustomerFactory(staff=True)
    deposit = approve_transaction(TransactionFactory(account=customer, amount="400"), approved_by=maker)

    admin = sign_in(maker, on=browser.new_page(), path="/admin/login/")
    admin.goto(admin.url.split("/admin")[0] + f"/admin/bank/transaction/{deposit.pk}/change/")
    admin.get_by_role("link", name="Reverse").click()
    admin.get_by_label("Reason").select_option(label="Bank error")
    admin.get_by_label("Details").fill("Deposit posted twice")
    admin.get_by_role("button", name="Open case").click()
    expect(admin.get_by_text(f"opened for {deposit.transaction_id}")).to_be_visible()
    assert BankAccount.objects.get(pk=customer.pk).held_balance == Decimal("400")

    case = ReversalRequest.objects.get(original=deposit)
    reviewer = sign_in(checker, on=browser.new_context().new_page(), path="/admin/login/")
    reviewer.goto(reviewer.url.split("/admin")[0] + f"/admin/bank/reversalrequest/{case.pk}/change/")
    reviewer.get_by_role("link", name="Reverse").click()
    reviewer.get_by_label("Reason for the decision").fill("Matches the duplicate on the teller log")
    reviewer.get_by_role("button", name="Reverse").click()

    expect(reviewer.get_by_text(f"{case.reference} was reversed")).to_be_visible()
    customer.refresh_from_db()
    assert (customer.balance, customer.held_balance) == (Decimal("1000"), Decimal("0"))
