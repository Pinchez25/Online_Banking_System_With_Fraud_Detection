import pytest
from django.db import connection
from django.test import Client
from django.urls import reverse

from accounts.models import User
from bank.models import Card, CardDetailsAccess, Notification
from tests.factories import BankAccountFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def card(customer):
    return customer.cards.get()


@pytest.fixture
def reveal(customer_client, card, password):
    def post(*, secret=password, target=card):
        return customer_client.post(reverse("bank:card-details", args=[target.pk]), {"password": secret})
    return post


def test_issued_cards_keep_no_readable_number_in_the_database(card):
    number = card.decrypt_number()
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM bank_card WHERE id = %s", [card.pk])
        row = cursor.fetchone()
    assert not any(number in str(value) for value in row)
    assert card.last4 == number[-4:]


def test_the_cards_page_shows_only_the_masked_number(customer_client, card):
    page = customer_client.get(reverse("bank:cards")).content.decode()
    assert card.masked_number in page and card.decrypt_number() not in page
    assert reverse("bank:card-details", args=[card.pk]) in page


def test_the_right_password_shows_the_details_and_alerts_the_customer(reveal, customer, card):
    response = reveal()
    number = card.decrypt_number()
    assert response.status_code == 200 and "no-store" in response["Cache-Control"]
    assert response.json() == {"number": " ".join(number[i:i + 4] for i in range(0, 16, 4)), "expiry": card.expiry,
                               "holder": customer.get_full_name()}
    assert list(CardDetailsAccess.objects.values_list("succeeded", "ip_address")) == [(True, "127.0.0.1")]
    assert Notification.objects.filter(recipient=customer, title="Card details viewed",
                                       body__contains=card.last4).exists()


def test_a_wrong_password_is_refused_and_logged_without_an_alert(reveal, customer):
    response = reveal(secret="wrong")
    assert response.status_code == 400 and response.json() == {"error": "That password is incorrect."}
    assert list(CardDetailsAccess.objects.values_list("succeeded", flat=True)) == [False]
    assert not Notification.objects.filter(recipient=customer, title="Card details viewed").exists()


def test_attempts_are_limited_per_hour(settings, reveal):
    settings.CARD_DETAILS = {**settings.CARD_DETAILS, "MAX_ATTEMPTS_PER_HOUR": 2}
    assert [reveal(secret="wrong").status_code, reveal().status_code, reveal().status_code] == [400, 200, 429]
    assert CardDetailsAccess.objects.count() == 2


@pytest.mark.parametrize("change", [
    lambda customer, card: Card.objects.filter(pk=card.pk).update(status=Card.Status.FROZEN),
    lambda customer, card: User.objects.filter(pk=customer.pk).update(is_blocked=True),
])
def test_frozen_cards_and_restricted_accounts_show_nothing(reveal, customer, card, change):
    change(customer, card)
    response = reveal()
    assert response.status_code == 403 and "number" not in response.json()
    assert not CardDetailsAccess.objects.exists()


def test_another_customers_card_is_not_found(reveal):
    assert reveal(target=BankAccountFactory().cards.get()).status_code == 404


def test_details_need_a_signed_in_post(customer_client, card):
    url = reverse("bank:card-details", args=[card.pk])
    assert Client().post(url, {"password": "x"}).status_code == 302
    assert customer_client.get(url).status_code == 405


def test_staff_see_the_access_log_but_not_the_number(staff, reveal, card):
    reveal()
    staff_client = Client()
    staff_client.force_login(staff)
    page = staff_client.get(reverse("admin:bank_card_change", args=[card.pk])).content.decode()
    assert "Requests to view card details" in page and "127.0.0.1" in page
    assert card.decrypt_number() not in page
