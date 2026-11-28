from django.contrib.auth import logout
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.cache import add_never_cache_headers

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


class PrivateResponseMiddleware:
    """Keeps signed-in pages out of browser and proxy caches, so Back after signing out
    asks the server again instead of showing account data from the cache."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.user.is_authenticated:
            add_never_cache_headers(response)
        return response
