import re
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect

from bank.models import AccountRequest, BankAccount
from bank.services.account_requests import request_account
from tests.factories import CustomerFactory, NotificationFactory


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
