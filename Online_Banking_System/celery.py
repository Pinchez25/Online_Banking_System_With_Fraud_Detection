from celery import Celery

app = Celery("bank_system")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
