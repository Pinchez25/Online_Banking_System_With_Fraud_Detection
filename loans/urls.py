from django.urls import path

from loans import views

app_name = "loans"
urlpatterns = [
    path("", views.LoanView.as_view(), name="index"),
    path("<int:pk>/answer/", views.answer_application, name="answer"),
    path("<int:pk>/cancel/", views.cancel_application, name="cancel"),
]
