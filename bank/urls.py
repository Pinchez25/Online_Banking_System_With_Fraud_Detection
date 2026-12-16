from django.urls import path, re_path

from . import views

app_name = "bank"
urlpatterns = [
    path("", views.HomeView.as_view(), name="dashboard"),
    path("accounts/switch/", views.switch_account, name="switch-account"),
    path("bank-accounts/", views.BankAccountsView.as_view(), name="accounts"),
    path("bank-accounts/requests/<uuid:pk>/respond/", views.respond_to_account_invitation,
         name="account-request-respond"),
    path("bank-accounts/requests/<uuid:pk>/cancel/", views.cancel_account_request, name="account-request-cancel"),
    path("bank-accounts/<uuid:pk>/mandate/", views.change_account_mandate, name="account-mandate"),
    path("bank-accounts/<uuid:pk>/mandate/answer/", views.answer_account_mandate, name="account-mandate-answer"),
    path("bank-accounts/<uuid:pk>/close/", views.close_account, name="account-close"),
    path("bank-accounts/<uuid:pk>/close/answer/", views.answer_account_closure, name="account-close-answer"),
    path("transactions/<uuid:pk>/co-sign/", views.co_sign_transaction, name="transaction-co-sign"),
    path("transactions/<uuid:pk>/cancel/", views.cancel_transaction, name="transaction-cancel"),
    path("deposit/", views.DepositMoneyView.as_view(), name="deposit-money"),
    path("withdraw/", views.WithdrawMoneyView.as_view(), name="withdraw-money"),
    path("send/", views.SendMoneyView.as_view(), name="send-money"),
    path("transactions/", views.TransactionListView.as_view(), name="transactions"),
    re_path(r"^transactions/export\.(?P<fmt>csv|pdf)$", views.TransactionExportView.as_view(), name="transactions-export"),
    path("statements/", views.StatementListView.as_view(), name="statements"),
    path("statements/<int:year>/<int:month>.pdf", views.StatementDownloadView.as_view(), name="statement-download"),
    path("cards/", views.CardListView.as_view(), name="cards"),
    path("cards/<int:pk>/details/", views.card_details, name="card-details"),
    re_path(r"^cards/(?P<pk>\d+)/(?P<action>freeze|unfreeze|cancel)/$", views.card_action, name="card-action"),
    path("beneficiaries/", views.BeneficiaryListView.as_view(), name="beneficiaries"),
    path("beneficiaries/<int:pk>/delete/", views.delete_beneficiary, name="beneficiary-delete"),
    path("reversals/", views.ReversalListView.as_view(), name="reversals"),
    path("reversals/<uuid:pk>/answer/", views.answer_reversal, name="reversal-answer"),
    path("reversals/<uuid:pk>/withdraw/", views.withdraw_reversal, name="reversal-withdraw"),
    path("settings/", views.settings_view, name="settings"),
    re_path(r"^help/(?P<page>fees|support|terms)/$", views.InfoPageView.as_view(), name="info"),
    path("notifications/", views.NotificationCentreView.as_view(), name="notification-centre"),
    path("notifications/read-all/", views.mark_all_notifications_read, name="notifications-read-all"),
    path("notifications/<int:pk>/read/", views.mark_notification_read, name="notification-read"),
]
