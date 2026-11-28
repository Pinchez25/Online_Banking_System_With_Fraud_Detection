from django.contrib.auth import logout
from django.shortcuts import redirect
from django.urls import reverse

from accounts.sessions import exceeded_absolute_lifetime


class SessionLifetimeMiddleware:
    """Signs the user out once their sign-in is older than SESSION_ABSOLUTE_TIMEOUT_SECONDS,
    however active they have been."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated and exceeded_absolute_lifetime(request.session):
            logout(request)
            return redirect(f"{reverse('accounts:login')}?reason=expired")
        return self.get_response(request)
