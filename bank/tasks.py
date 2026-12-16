from celery import shared_task

from bank.services.joint_accounts import expire_unanswered
from bank.services.reversals import escalate_unanswered


@shared_task(ignore_result=True)
def escalate_unanswered_reversals() -> int:
    return escalate_unanswered()


@shared_task(ignore_result=True)
def expire_unanswered_payments() -> int:
    return expire_unanswered()
