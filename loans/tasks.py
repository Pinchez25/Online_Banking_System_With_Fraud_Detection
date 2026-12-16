from celery import shared_task

from loans.services import expire_unanswered_applications


@shared_task(ignore_result=True)
def expire_unanswered_loan_applications() -> int:
    return expire_unanswered_applications()
