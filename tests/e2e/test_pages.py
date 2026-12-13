import re
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from playwright.sync_api import expect

from bank.models import Beneficiary
from bank.services.approval import approve_transaction
from loans.models import Loan
from tests.factories import BankAccountFactory, CustomerFactory, NotificationFactory, TransactionFactory, account_of


def test_the_loan_form_previews_the_instalment_then_applies(sign_in, customer):
    page = sign_in(customer)
    page.get_by_role("link", name="Loans").click()
    page.fill("#id_principal", "60000")
    page.select_option("#id_term_months", "12")
    expect(page.locator("[data-loan-quote-output]")).to_have_text(re.compile(r"About KES [\d,]+\.\d{2} a month"))

    page.fill("#id_purpose", "School fees")
    page.get_by_role("button", name="Submit application").click()
    expect(page.get_by_text("Your loan application was submitted for review.")).to_be_visible()
    assert Loan.objects.get(account=account_of(customer)).status == Loan.Status.APPLIED


def test_customers_add_and_remove_beneficiaries(sign_in, customer):
    payee = BankAccountFactory()
    page = sign_in(customer)
    page.get_by_role("link", name="Beneficiaries", exact=True).click()
    page.fill("#id_account_number", payee.number)
    page.fill("#id_nickname", "Landlord")
    page.get_by_role("button", name="Add beneficiary").click()
    expect(page.get_by_text("Landlord was added to your beneficiaries.")).to_be_visible()

    page.get_by_role("button", name="Remove Landlord").click()
    expect(page.get_by_text("Beneficiary removed.")).to_be_visible()
    assert not Beneficiary.objects.exists()


def test_a_transfer_sent_in_error_is_asked_back_and_returned(sign_in, browser, transactional_db):
    sender, payee, staff = BankAccountFactory(balance="1000"), BankAccountFactory(), CustomerFactory(staff=True)
    transfer = approve_transaction(
        TransactionFactory(account=sender, type="T", recipient=payee, amount="250"), approved_by=staff)

    page = sign_in(sender.primary_holder())
    page.get_by_role("link", name="Reversals").click()
    page.select_option("#id_original", str(transfer.pk))
    page.select_option("#id_reason", "wrong_recipient")
    page.fill("#id_details", "One digit off in the account number")
    page.get_by_role("button", name="Send request").click()
    expect(page.get_by_text("The recipient has been asked to return the money.")).to_be_visible()

    recipient = sign_in(payee.primary_holder(), on=browser.new_context().new_page())
    expect(recipient.get_by_text("on hold for a reversal")).to_be_visible()
    recipient.get_by_role("link", name="Reversals").click()
    expect(recipient.get_by_text("One digit off in the account number")).to_be_visible()
    recipient.get_by_role("button", name="Return the money").click()
    expect(recipient.get_by_text("The money has been returned.")).to_be_visible()
    sender.refresh_from_db()
    assert sender.balance == Decimal("1000")


def test_filters_narrow_the_transaction_history(sign_in, customer):
    TransactionFactory.create_batch(3, account=account_of(customer))
    TransactionFactory(account=account_of(customer), type="W")
    page = sign_in(customer)
    page.get_by_role("link", name="Transactions").click()
    expect(page.locator(".table tbody tr")).to_have_count(4)

    page.select_option("#id_type", "W")
    page.get_by_role("button", name="Apply").click()
    expect(page.locator(".table tbody tr")).to_have_count(1)
    expect(page.locator(".table tbody tr")).to_contain_text("Withdrawal")
    expect(page.get_by_role("link", name="Clear")).to_be_visible()


def test_monthly_statements_download_as_pdf(sign_in, transactional_db):
    account = BankAccountFactory(opened_at=timezone.now() - timedelta(days=40))
    page = sign_in(account.primary_holder())
    page.get_by_role("link", name="Statements").click()
    with page.expect_download() as download:
        page.get_by_role("link", name="Download PDF").first.click()
    assert download.value.suggested_filename.startswith("statement-")
    assert open(download.value.path(), "rb").read(4) == b"%PDF"


def test_the_alerts_popover_lists_and_clears_notifications(sign_in, customer):
    NotificationFactory(recipient=customer, title="Card frozen")
    page = sign_in(customer)
    expect(page.locator("[data-notification-count='alert']")).to_have_text("1")
    page.get_by_role("button", name="Alerts").click()
    expect(page.get_by_text("Card frozen")).to_be_visible()
    page.locator("[data-notification-list='alert']").locator("..").get_by_role("button", name="Mark all read").click()
    expect(page.locator("[data-notification-count='alert']")).to_be_hidden()
    expect(page.get_by_text("You're all caught up.")).to_be_visible()
    expect(page).not_to_have_url(re.compile(r"/notifications/"))


def test_marking_one_read_stays_put_and_opening_one_shows_the_centre(sign_in, customer):
    NotificationFactory(recipient=customer, title="Card frozen")
    NotificationFactory(recipient=customer, title="Loan approved")
    page = sign_in(customer)
    start = page.url
    page.get_by_role("button", name="Alerts").click()
    page.get_by_role("button", name="Mark Card frozen as read").click()

    expect(page.locator("[data-notification-count='alert']")).to_have_text("1")
    expect(page.locator("[data-notification-list='alert']").get_by_text("Card frozen")).to_have_count(0)
    expect(page.locator("[data-notification-list='alert']")).not_to_contain_text("Just now")
    assert page.url == start

    page.get_by_role("button", name="View Loan approved").click()
    expect(page).to_have_url(re.compile(r"/notifications/\?kind=alert$"))
    expect(page.locator("[data-notification-count='alert']")).to_be_hidden()
