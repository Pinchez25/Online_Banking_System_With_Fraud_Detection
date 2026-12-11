from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("i18n/", include("django.conf.urls.i18n")),
    path("admin/", admin.site.urls),
    path("", include("bank.urls", namespace="bank")),
    path("accounts/", include("accounts.urls", namespace="accounts")),
    path("loans/", include("loans.urls", namespace="loans")),
]
