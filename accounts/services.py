"""Changes to customers and their profiles that views and the admin share."""
from django.db import transaction

from .models import Profile


def update_profile(form, next_of_kin) -> Profile:
    """Save a valid profile form and next-of-kin formset together, or neither."""
    with transaction.atomic():
        profile = form.save()
        next_of_kin.instance = profile
        next_of_kin.save()
    return profile


def deactivate_customers(customers) -> int:
    """Deactivate the active customers among `customers`; returns how many."""
    count = 0
    for customer in customers.filter(is_active=True).iterator():
        customer.deactivate()
        count += 1
    return count


def unblock_customers(customers) -> int:
    """Lift the fraud block on `customers`; returns how many were blocked."""
    return customers.filter(is_blocked=True).update(is_blocked=False)
