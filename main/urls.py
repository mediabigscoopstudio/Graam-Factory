from django.conf import settings
from django.conf.urls.static import static
from django.urls import include, path

from accounts.views import logout_view, unauthorized_view

from . import views

urlpatterns = [
    path('', views.home, name='home'),
    path('about/', views.about, name='about'),
    path('support/', views.support, name='support'),
    path('terms-and-conditions/', views.terms, name='terms'),
    path('privacy-policy/', views.privacy, name='privacy'),
    path('delivery-policy/', views.delivery_policy, name='delivery_policy'),
    path('payment-policy/', views.payment_policy, name='payment_policy'),
    path('login/', views.login_view, name='login'),
    path('logout/', logout_view, name='logout'),
    path('unauthorized/', unauthorized_view, name='unauthorized'),
    path('accounts/', include('accounts.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
