from django.contrib import admin
from django.urls import path

from accounts.views import unauthorized_view

from . import audit_views, documents, products, sellers, views

urlpatterns = [
    # Must come before the admin include. Admin login is not a second, unthrottled login path.
    path('admin/login/', views.admin_login_redirect),
    path('admin/', admin.site.urls),
    path('', views.index_view, name='index'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('unauthorized/', unauthorized_view, name='unauthorized'),
    path('dashboard/', views.dashboard_view, name='dashboard'),
    path('ui/', views.ui_index_view, name='ui'),

    path('sellers/', sellers.seller_list_view, name='sellers_list'),
    path('sellers/<int:pk>/', sellers.seller_detail_view, name='seller_detail'),
    path('sellers/<int:pk>/status/', sellers.seller_status_action_view, name='seller_status_action'),
    path('sellers/<int:pk>/categories/<int:sc_pk>/status/', sellers.seller_category_action_view,
         name='seller_category_action'),
    path('sellers/<int:pk>/documents/<int:doc_pk>/review/', sellers.document_review_action_view,
         name='document_review_action'),
    path('documents/<int:pk>/file/', documents.document_file_view, name='document_file'),

    path('products/', products.product_list_view, name='products_list'),
    path('products/<int:pk>/', products.product_detail_view, name='product_detail'),
    path('products/<int:pk>/moderate/', products.product_moderate_view, name='product_moderate'),
    path('products/<int:pk>/activate/', products.product_activate_view, name='product_activate'),
    path('products/<int:pk>/stop/', products.product_stop_view, name='product_stop'),

    path('audit/', audit_views.audit_list_view, name='audit_list'),
    path('audit/export/', audit_views.audit_export_view, name='audit_export'),
]
