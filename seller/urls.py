from django.urls import path

from accounts.views import logout_view, unauthorized_view

from . import views

urlpatterns = [
    path('', views.index_view, name='index'),
    path('login/', views.login_view, name='login'),
    path('logout/', logout_view, name='logout'),
    path('unauthorized/', unauthorized_view, name='unauthorized'),
    path('dashboard/', views.dashboard_view, name='dashboard'),
    path('onboarding/', views.onboarding_view, name='onboarding'),
]
