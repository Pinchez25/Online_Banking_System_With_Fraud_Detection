import pytest
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import override_settings

from bank.models import Card
from bank.services import card_vault

NUMBER = "4242424242424242"
OTHER_KEY = "b3RoZXIta2V5LWZvci1jYXJkLW51bWJlcnMtMDAwMDA="


def test_numbers_round_trip_and_never_appear_in_the_ciphertext():
    token = card_vault.encrypt(NUMBER)
    assert NUMBER not in token and card_vault.decrypt(token) == NUMBER
    assert card_vault.encrypt(NUMBER) != token


def test_digests_are_stable_per_number_and_per_key():
    digest = card_vault.digest(NUMBER)
    assert digest == card_vault.digest(NUMBER) != card_vault.digest("4000056655665556")
    with override_settings(CARD_ENCRYPTION_KEY=OTHER_KEY):
        assert card_vault.digest(NUMBER) != digest
    assert card_vault.digest(NUMBER) not in {NUMBER, card_vault.encrypt(NUMBER)}


def test_a_malformed_key_is_a_configuration_error():
    with override_settings(CARD_ENCRYPTION_KEY="not-a-key"), pytest.raises(ImproperlyConfigured):
        card_vault.encrypt(NUMBER)


def test_a_card_stores_only_the_encrypted_number_digest_and_last_four():
    card = Card()
    card.set_number(NUMBER)
    assert (card.last4, card.masked_number, card.decrypt_number()) == ("4242", "•••• •••• •••• 4242", NUMBER)
    assert card.number_digest == card_vault.digest(NUMBER) and NUMBER not in card.number_ciphertext


def test_a_card_refuses_an_invalid_number():
    with pytest.raises(ValidationError):
        Card().set_number("4242424242424241")
