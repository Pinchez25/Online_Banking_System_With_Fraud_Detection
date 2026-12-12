import re
from urllib.parse import parse_qs, urlparse

from django.urls import reverse
from playwright.sync_api import expect

from accounts.models import User
from bank.models import AccountRequest, BankAccount
from bank.services.account_requests import request_account
from tests.factories import PASSWORD, CustomerFactory, NotificationFactory
from tests.uploads import documents


def test_the_button_pressed_is_sent_with_the_form(sign_in, customer):
    partner = CustomerFactory(account__balance="100")
    invitation = request_account(partner, BankAccount.Type.SAVINGS, co_holder_email=customer.email)
    page = sign_in(customer)
    page.get_by_role("link", name="Accounts", exact=True).click()

    page.get_by_role("button", name="Decline").click()
    expect(page.get_by_text("Invitations")).to_have_count(0)
    invitation.refresh_from_db()
    assert invitation.status == AccountRequest.Status.DECLINED


def test_a_search_replaces_the_previous_query_and_back_returns_to_it(sign_in, customer):
    page = sign_in(customer)
    page.get_by_role("link", name="Transactions").click()
    page.get_by_label("Reference").fill("FIRST")
    page.get_by_role("button", name="Apply").click()
    expect(page).to_have_url(re.compile(r"q=FIRST"))

    page.get_by_label("Reference").fill("SECOND")
    page.get_by_role("button", name="Apply").click()
    expect(page).to_have_url(re.compile(r"q=SECOND"))
    assert parse_qs(urlparse(page.url).query)["q"] == ["SECOND"]

    page.go_back()
    expect(page).to_have_url(re.compile(r"q=FIRST"))
    expect(page.get_by_label("Reference")).to_have_value("FIRST")


def test_a_link_to_a_section_scrolls_without_reloading_the_page(sign_in, customer):
    page = sign_in(customer)
    page.get_by_role("link", name="Settings").first.click()
    page.evaluate("document.body.dataset.marker = 'kept'")

    page.locator(".settings__nav, nav").get_by_role("link", name="Security").first.click()
    expect(page).to_have_url(re.compile(r"#security$"))
    page.go_back()
    expect(page).not_to_have_url(re.compile(r"#security$"))
    assert page.evaluate("document.body.dataset.marker") == "kept"


def test_a_server_error_shows_its_page(sign_in, visit, customer):
    notification = NotificationFactory(recipient=customer, title="Gone soon")
    page = visit(sign_in(customer), "/notifications/")
    notification.delete()

    page.locator(".notification-centre__item", has_text="Gone soon").get_by_role("button", name="Mark read").click()
    expect(page.get_by_role("heading", name="Not Found")).to_be_visible()


def eyes_work(page, expected: int):
    fields = page.locator("input[type='password'], input[data-password-toggled]")
    expect(fields).to_have_count(expected)
    for field in fields.all():
        eye = field.locator("xpath=following-sibling::button[contains(@class, 'field__icon-btn')]")
        expect(eye).to_have_attribute("aria-label", "Show password")
        expect(field).not_to_have_accessible_name(re.compile("Show password"))
        if field.is_visible():
            eye.click()
            expect(field).to_have_attribute("type", "text")
            expect(eye).to_have_attribute("aria-label", "Hide password")
            eye.click()
            expect(field).to_have_attribute("type", "password")


def test_every_password_field_has_an_eye(visit, sign_in, page, customer):
    eyes_work(visit(page, reverse("accounts:login")), 1)
    eyes_work(visit(page, reverse("accounts:register")), 2)
    sign_in(customer)
    for path, fields in ((reverse("accounts:password-change"), 3), (reverse("accounts:account-deactivate"), 1),
                         (reverse("bank:cards"), 1)):
        eyes_work(visit(page, path), fields)


def test_a_form_with_errors_keeps_what_was_entered_including_files(sign_in, visit, page):
    applicant = CustomerFactory(unverified=True)
    visit(sign_in(applicant), reverse("accounts:kyc"))
    entered = {"id_number": "31234567", "date_of_birth": "2015-01-01", "kra_pin": "A123456789B",
               "phone_number": "+254712345678", "address": "4 Ngong Road", "city": "Nairobi", "occupation": "Nurse"}
    for field, value in entered.items():
        page.fill(f"#id_{field}", value)
    page.select_option("#id_source_of_funds", "salary")
    page.select_option("#id_monthly_income", "50k_100k")
    for field, upload in documents().items():
        page.set_input_files(f"#id_{field}", files=[{"name": upload.name, "mimeType": upload.content_type,
                                                     "buffer": upload.read()}])
    page.get_by_label("Current").check()
    page.check("#id_declaration")
    page.get_by_role("button", name="Submit for verification").click()

    expect(page.locator(".field__error").first).to_be_visible()
    for field, value in entered.items():
        expect(page.locator(f"#id_{field}")).to_have_value(value)
    expect(page.locator("#id_monthly_income")).to_have_value("50k_100k")
    expect(page.get_by_label("Current")).to_be_checked()
    expect(page.locator("#id_declaration")).to_be_checked()
    for field in documents():
        assert page.eval_on_selector(f"#id_{field}", "input => input.files.length") == 1, field

    page.fill("#id_date_of_birth", "1992-03-04")
    page.get_by_role("button", name="Submit for verification").click()
    expect(page.get_by_text("We're checking your details.")).to_be_visible()
    kyc = User.objects.get(pk=applicant.pk).kyc
    assert kyc.id_front and kyc.id_back and kyc.selfie


def test_the_pressed_button_shows_a_spinner_until_the_answer_arrives(visit, page, customer):
    held = []
    page.route("**/accounts/login/", lambda route: held.append(route) if route.request.method == "POST"
               else route.continue_())
    visit(page, reverse("accounts:login"))
    page.fill("#id_username", customer.email)
    page.fill("#id_password", PASSWORD)
    button = page.locator("form button[type='submit']").first
    button.click()

    expect(button).to_have_class(re.compile(r"\bis-loading\b"))
    expect(button).to_be_disabled()
    held[0].continue_()
    expect(page).not_to_have_url(re.compile(r"/accounts/login/"))
