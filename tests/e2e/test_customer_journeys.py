import re
from decimal import Decimal

from playwright.sync_api import expect

from accounts.models import User
from bank.models import AccountHolder, BankAccount, Transaction
from bank.products import Mandate
from bank.services.account_requests import respond_to_invitation
from bank.services.onboarding import approve_kyc
from bank.services.transactions import request_transaction
from tests.factories import PASSWORD, BankAccountFactory, BeneficiaryFactory, CustomerFactory, account_of
from tests.uploads import documents


def test_an_applicant_verifies_waits_for_approval_then_deposits(visit, page):
    visit(page, "/accounts/register/")
    for field, value in {"first_name": "Amina", "last_name": "Otieno", "email": "amina@example.com",
                         "username": "amina", "password1": "S3cure-pass-phrase",
                         "password2": "S3cure-pass-phrase"}.items():
        page.fill(f"#id_{field}", value)
    page.check("#id_terms")
    page.click("button:has-text('Create account')")

    expect(page.get_by_role("heading", name="Verify your identity")).to_be_visible()
    for field, value in {"id_number": "31234567", "date_of_birth": "1992-03-04", "kra_pin": "A123456789B",
                         "phone_number": "+254712345678", "address": "4 Ngong Road", "city": "Nairobi",
                         "occupation": "Nurse"}.items():
        page.fill(f"#id_{field}", value)
    page.select_option("#id_source_of_funds", "salary")
    page.select_option("#id_monthly_income", "50k_100k")
    for field, upload in documents().items():
        page.set_input_files(f"#id_{field}", files=[{"name": upload.name, "mimeType": upload.content_type,
                                                     "buffer": upload.read()}])
    page.get_by_label("Current").check()
    page.check("#id_declaration")
    page.get_by_role("button", name="Submit for verification").click()

    expect(page.get_by_text("We're checking your details.")).to_be_visible()
    expect(page.get_by_role("button", name="Deposit")).to_be_disabled()

    kyc = User.objects.get(email="amina@example.com").kyc
    assert kyc.id_front and kyc.id_back and kyc.selfie
    account = approve_kyc(kyc)
    assert account.type == BankAccount.Type.CURRENT
    page.reload()
    page.get_by_role("button", name="Deposit").click()
    page.locator("#depositModal input[name='amount']").fill("2500")
    page.locator("#depositModal button[type='submit']").click()

    expect(page.get_by_text(re.compile(r"Deposit request \w+ received"))).to_be_visible()
    expect(page.locator(".table tbody tr").first).to_contain_text("Pending approval")


def test_send_money_to_a_saved_beneficiary_then_export_it(sign_in, customer):
    payee = BankAccountFactory(holder__first_name="Juma", holder__last_name="Bakari")
    BeneficiaryFactory(owner=customer, recipient=payee, nickname="Juma")
    page = sign_in(customer)

    page.get_by_role("button", name="Send to Juma").click()
    expect(page.locator("#sendMoneyModal input[name='recipient']")).to_have_value(payee.number)
    page.locator("#sendMoneyModal input[name='amount']").fill("1200")
    page.locator("#sendMoneyModal button[type='submit']").click()
    expect(page.get_by_text(re.compile(r"Transfer request \w+ received"))).to_be_visible()

    page.get_by_role("link", name="Transactions").click()
    expect(page.locator(".table tbody tr").first).to_contain_text("Transfer to Juma Bakari")
    with page.expect_download() as download:
        page.get_by_role("link", name="CSV").click()
    reference = Transaction.objects.get(recipient=payee).transaction_id
    assert reference in open(download.value.path()).read()


def test_a_card_is_cancelled_replaced_and_withdrawals_need_none(sign_in, customer):
    page = sign_in(customer)
    page.get_by_role("link", name="Cards").click()
    page.get_by_role("button", name="Freeze card").click()
    expect(page.locator(".pill--frozen")).to_be_visible()
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Cancel card").click()
    expect(page.locator(".pill--cancelled")).to_be_visible()

    page.get_by_role("button", name="Get card").click()
    expect(page.get_by_text(re.compile(r"Your virtual card .+ is ready."))).to_be_visible()
    expect(page.locator(".pill--active")).to_be_visible()

    customer.cards.update(status="cancelled")
    page.get_by_role("link", name="Overview").click()
    page.get_by_role("button", name="Withdraw").click()
    page.locator("#withdrawModal input[name='amount']").fill("100")
    page.locator("#withdrawModal button[type='submit']").click()
    expect(page.get_by_text(re.compile(r"Withdrawal request \w+ received"))).to_be_visible()
    assert Transaction.objects.get().type == "W"


def test_idle_customers_are_warned_then_signed_out(settings, sign_in, customer):
    settings.SESSION_IDLE_TIMEOUT_SECONDS = settings.SESSION_COOKIE_AGE = 6
    settings.SESSION_TIMEOUT_WARNING_SECONDS = 4
    page = sign_in(customer)

    dialog = page.locator("#sessionTimeoutModal")
    expect(dialog).to_be_visible(timeout=5000)
    page.get_by_role("button", name="Stay signed in").click()
    expect(dialog).to_be_hidden()

    page.wait_for_url(re.compile(r"/accounts/login/\?reason=idle"), timeout=12000)
    expect(page.get_by_text("You were signed out")).to_be_visible()


def test_back_after_signing_out_shows_the_login_page_not_the_account(sign_in, customer):
    page = sign_in(customer)
    page.get_by_role("link", name="Transactions").click()
    page.locator(".sidebar__footer").get_by_role("button", name="Sign out").click()
    page.wait_for_url(re.compile(r"/accounts/login/"))

    page.go_back()
    page.wait_for_url(re.compile(r"/accounts/login/"))
    expect(page.locator(".sidebar")).to_have_count(0)


def test_a_customer_with_two_accounts_switches_between_them(sign_in, customer):
    savings = account_of(customer)
    current = BankAccountFactory(holder=customer, type=BankAccount.Type.CURRENT, balance="7000", card=False)
    page = sign_in(customer)
    expect(page.locator(".topbar__profile")).to_contain_text(savings.number)

    page.locator(".account-strip").get_by_role("button", name=re.compile(current.number)).click()
    expect(page.locator(".topbar__profile")).to_contain_text(current.number)
    expect(page.locator(".card--accent .card__figure")).to_contain_text("7,000.00")

    page.get_by_role("button", name="Deposit").click()
    expect(page.locator("#depositModal select[name='account']")).to_have_value(str(current.pk))


def test_customers_open_a_savings_account_and_answer_a_joint_invitation(sign_in, customer):
    page = sign_in(customer)
    page.get_by_role("link", name="Accounts", exact=True).click()
    page.get_by_label("Current").check()
    page.get_by_role("button", name="Open account").click()
    expect(page.get_by_text(re.compile(r"Account \S+ is open\."))).to_be_visible()
    current = BankAccount.objects.held_by(customer).get(type=BankAccount.Type.CURRENT)
    expect(page.get_by_text(f"Account {current.number} is open.")).to_be_visible()
    expect(page.locator(".topbar__profile")).to_contain_text(current.number)

    partner = CustomerFactory(first_name="Juma", last_name="Bakari")
    page.get_by_label("Share it with another customer").check()
    page.get_by_label("Co-holder's email").fill(partner.email)
    page.get_by_role("button", name="Open account").click()
    expect(page.get_by_text("Invitation sent.")).to_be_visible()
    expect(page.locator(".row-list__item", has_text="Juma Bakari")).to_contain_text("Waiting for the co-holder")

    request = customer.account_requests.get(co_holder=partner)
    respond_to_invitation(request, partner, accept=True)
    page.reload()
    expect(page.locator(".row-list__item", has_text="Juma Bakari")).to_contain_text("Under bank review")


def test_joint_holders_sign_for_each_other_and_agree_on_who_signs(sign_in, customer):
    account = account_of(customer)
    BankAccount.objects.filter(pk=account.pk).update(balance=Decimal("50000"), mandate=Mandate.BOTH)
    partner = CustomerFactory(first_name="Juma", last_name="Bakari", account=False)
    AccountHolder.objects.create(account=account, customer=partner, role=AccountHolder.Role.JOINT)
    txn = request_transaction(account=account, txn_type="T", amount="1500", requested_by=partner,
                              recipient=BankAccountFactory())

    page = sign_in(customer)
    page.get_by_role("link", name="Accounts", exact=True).click()
    expect(page.locator(".account-tile")).to_contain_text("Signed for by: Both of you together")
    waiting = page.locator(".row-list__item", has_text=txn.transaction_id)
    expect(waiting).to_contain_text("Juma Bakari asked to make a transfer")
    waiting.get_by_role("button", name="Approve").click()
    expect(page.get_by_text("Approved. The payment goes on to screening")).to_be_visible()
    assert Transaction.objects.get(pk=txn.pk).co_signed_by == customer

    change = page.locator(".account-tile__change")
    change.get_by_text("Change who signs").click()
    limit = change.get_by_label("Most either of you may move alone")
    expect(limit).to_be_hidden()
    change.get_by_label("Either holder up to a limit, both above it").check()
    limit.fill("2000")
    change.get_by_role("button", name="Save").click()
    expect(page.get_by_text("We've asked the other holder to agree to the change.")).to_be_visible()
    expect(page.locator(".account-tile__proposal")).to_contain_text("Waiting for the other holder")

    request_form = page.locator("[data-account-request]")
    expect(request_form.get_by_text("Who signs for payments")).to_be_hidden()
    request_form.get_by_label("Share it with another customer").check()
    expect(request_form.get_by_text("Who signs for payments")).to_be_visible()
    expect(request_form.get_by_label("Most either of you may move alone")).to_be_hidden()


def test_a_blocked_customer_can_look_but_not_send(sign_in, customer):
    User.objects.filter(pk=customer.pk).update(is_blocked=True)
    page = sign_in(customer)

    expect(page.get_by_text("Your account is restricted.")).to_be_visible()
    expect(page.get_by_role("button", name="Send money")).to_be_disabled()
    expect(page.get_by_role("button", name="Withdraw")).to_be_disabled()

    page.get_by_role("link", name="Transactions").click()
    expect(page).to_have_url(re.compile(r"/transactions/"))
    expect(page.get_by_text("Your account is restricted.")).to_be_visible()


def test_the_eye_shows_card_details_after_the_password_then_hides_them(settings, sign_in, customer):
    settings.CARD_DETAILS = {**settings.CARD_DETAILS, "VISIBLE_SECONDS": 3}
    card = customer.cards.get()
    full = " ".join(card.decrypt_number()[i:i + 4] for i in range(0, 16, 4))
    page = sign_in(customer)
    page.get_by_role("link", name="Cards").click()
    number = page.locator("[data-card-number]")
    expect(page.locator(".bank-card").get_by_text(account_of(customer).number)).to_be_visible()

    page.get_by_role("button", name="Show card details").click()
    page.get_by_label("Password", exact=True).fill("not-my-password")
    page.get_by_role("button", name="Show details").click()
    expect(page.get_by_text("That password is incorrect.")).to_be_visible()
    expect(number).to_have_text(card.masked_number)

    page.get_by_label("Password", exact=True).fill(PASSWORD)
    page.get_by_role("button", name="Show details").click()
    expect(number).to_have_text(full)
    expect(page.get_by_role("button", name="Copy card number")).to_be_visible()
    expect(number).to_have_text(card.masked_number, timeout=6000)

    page.get_by_role("button", name="Show card details").click()
    page.get_by_label("Password", exact=True).fill(PASSWORD)
    page.get_by_role("button", name="Show details").click()
    expect(number).to_have_text(full)
    page.get_by_role("button", name="Hide card details").click()
    expect(number).to_have_text(card.masked_number)
    expect(page.get_by_role("button", name="Copy card number")).to_be_hidden()
