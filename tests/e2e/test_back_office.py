from decimal import Decimal

from playwright.sync_api import expect

from accounts.models import Account
from bank.models import ReversalRequest
from bank.services.approval import approve_transaction
from tests.factories import AccountFactory, TransactionFactory


def test_staff_open_an_application_and_the_customer_can_bank(browser, sign_in, transactional_db):
    applicant = AccountFactory(pending=True)
    staff = AccountFactory(staff=True)

    admin = sign_in(staff, on=browser.new_page(), path="/admin/login/")
    admin.goto(admin.url.split("/admin")[0] + f"/admin/accounts/account/{applicant.pk}/change/")
    admin.get_by_role("link", name="Approve & open").click()
    expect(admin.get_by_text("application was approved")).to_be_visible()

    applicant.refresh_from_db()
    assert applicant.status == Account.Status.ACTIVE
    customer = sign_in(applicant)
    expect(customer.locator(".card__figure", has_text=applicant.account_number)).to_be_visible()
    expect(customer.get_by_role("button", name="Deposit")).to_be_enabled()


def test_staff_correct_a_mistaken_deposit_with_a_second_pair_of_eyes(browser, sign_in, transactional_db):
    customer = AccountFactory(bank_balances="1000")
    maker, checker = AccountFactory(staff=True), AccountFactory(staff=True)
    deposit = approve_transaction(TransactionFactory(account=customer, amount="400"), approved_by=maker)

    admin = sign_in(maker, on=browser.new_page(), path="/admin/login/")
    admin.goto(admin.url.split("/admin")[0] + f"/admin/bank/transaction/{deposit.pk}/change/")
    admin.get_by_role("link", name="Reverse").click()
    admin.get_by_label("Reason").select_option(label="Bank error")
    admin.get_by_label("Details").fill("Deposit posted twice")
    admin.get_by_role("button", name="Open case").click()
    expect(admin.get_by_text(f"opened for {deposit.transaction_id}")).to_be_visible()
    assert Account.objects.get(pk=customer.pk).held_balance == Decimal("400")

    case = ReversalRequest.objects.get(original=deposit)
    reviewer = sign_in(checker, on=browser.new_context().new_page(), path="/admin/login/")
    reviewer.goto(reviewer.url.split("/admin")[0] + f"/admin/bank/reversalrequest/{case.pk}/change/")
    reviewer.get_by_role("link", name="Reverse").click()
    reviewer.get_by_label("Reason for the decision").fill("Matches the duplicate on the teller log")
    reviewer.get_by_role("button", name="Reverse").click()

    expect(reviewer.get_by_text(f"{case.reference} was reversed")).to_be_visible()
    customer.refresh_from_db()
    assert (customer.bank_balances, customer.held_balance) == (Decimal("1000"), Decimal("0"))
