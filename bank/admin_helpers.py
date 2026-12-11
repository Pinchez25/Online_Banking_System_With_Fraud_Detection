from django.http import HttpResponse
from django.shortcuts import redirect


def hx_redirect(request, url):
    """Redirect, including out of an htmx dialog."""
    return HttpResponse(headers={"HX-Redirect": url}) if request.headers.get("HX-Request") else redirect(url)


def back(request, fallback_url):
    """Back to the page the action was taken from, or `fallback_url`."""
    return redirect(request.headers.get("referer") or fallback_url)
