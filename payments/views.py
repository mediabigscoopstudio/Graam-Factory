from django.http import HttpResponse, HttpResponseNotAllowed
from django.views.decorators.csrf import csrf_exempt

from .gateway import webhook_secret_from_env
from .webhooks import receive


@csrf_exempt
def razorpay_webhook(request):
    """Razorpay calls this. CSRF does not apply; the HMAC signature over the raw body does.

    Needs only RAZORPAY_WEBHOOK_SECRET. It never needs the API keys.
    """
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    status, message = receive(
        request.body,
        signature=request.headers.get('X-Razorpay-Signature', ''),
        header_event_id=request.headers.get('X-Razorpay-Event-Id', ''),
        secret=webhook_secret_from_env(),
    )
    return HttpResponse(message, status=status, content_type='text/plain')
