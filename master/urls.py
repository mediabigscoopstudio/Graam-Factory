from django.contrib import admin
from django.urls import path

from accounts.views import logout_view, unauthorized_view

from . import views

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', views.index_view, name='index'),
    path('login/', views.login_view, name='login'),
    path('logout/', logout_view, name='logout'),
    path('unauthorized/', unauthorized_view, name='unauthorized'),
    path('dashboard/', views.dashboard_view, name='dashboard'),
]
