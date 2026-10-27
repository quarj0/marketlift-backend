"""Public signed marketing opt-out; GET confirms, POST makes the change."""
from django.http import HttpResponse
from django.utils.html import format_html
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .marketing import unsubscribe_user


@csrf_exempt  # A signed, time-bound token is required; no session cookie is used.
@require_http_methods(["GET", "POST"])
def marketing_unsubscribe(request, token: str):
    if request.method == "POST":
        success = unsubscribe_user(token)
        response = HttpResponse(
            "<h1>Marketing emails disabled</h1><p>You will no longer receive "
            "promotional email from Marketlift.</p>" if success
            else "<h1>Link expired or invalid</h1><p>Update your preferences "
                 "after signing in to Marketlift.</p>",
            content_type="text/html; charset=utf-8",
            status=200 if success else 400,
        )
    else:
        response = HttpResponse(
            format_html(
                "<!doctype html><html lang='en'><head>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>Unsubscribe from Marketlift</title></head>"
                "<body style='font:16px system-ui;max-width:38rem;margin:3rem auto;padding:1rem'>"
                "<h1>Stop Marketlift marketing emails?</h1>"
                "<p>You can enable them again later in your account settings.</p>"
                "<form method='post'><button type='submit' "
                "style='padding:0.8rem 1.2rem'>Unsubscribe</button></form>"
                "</body></html>"
            ),
            content_type="text/html; charset=utf-8",
        )
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
