from django.db import migrations

from bank.services import card_vault


def encrypt_numbers(apps, schema_editor):
    Card = apps.get_model("bank", "Card")
    for card in Card.objects.filter(number_ciphertext__isnull=True).iterator():
        card.number_ciphertext = card_vault.encrypt(card.number)
        card.number_digest = card_vault.digest(card.number)
        card.last4 = card.number[-4:]
        card.save(update_fields=["number_ciphertext", "number_digest", "last4"])


def decrypt_numbers(apps, schema_editor):
    Card = apps.get_model("bank", "Card")
    for card in Card.objects.iterator():
        card.number = card_vault.decrypt(card.number_ciphertext)
        card.save(update_fields=["number"])


class Migration(migrations.Migration):
    dependencies = [
        ("bank", "0012_card_number_encrypted_fields"),
    ]

    operations = [migrations.RunPython(encrypt_numbers, decrypt_numbers)]
