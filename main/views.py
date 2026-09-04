from django.shortcuts import render


def home(request):
    return render(request, 'main/home.html')


def about(request):
    return render(request, 'main/about.html')


def support(request):
    return render(request, 'main/support.html')


def terms(request):
    return render(request, 'main/terms.html', {'page_title': 'Terms & Conditions'})


def privacy(request):
    return render(request, 'main/privacy.html', {'page_title': 'Privacy Policy'})


def delivery_policy(request):
    return render(request, 'main/delivery_policy.html', {'page_title': 'Delivery Policy'})


def payment_policy(request):
    return render(request, 'main/payment_policy.html', {'page_title': 'Payment Policy'})
