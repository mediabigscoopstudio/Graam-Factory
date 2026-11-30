from django.contrib import admin
from django.urls import path

from accounts.views import unauthorized_view

from . import audit_views, categories, commerce_views as cv, documents, products, qualify, sellers, views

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
    path('products/<int:pk>/review/', qualify.product_review_view, name='product_review'),
    path('products/<int:pk>/review/decide/', qualify.product_review_submit_view, name='product_review_submit'),
    path('products/<int:pk>/category/', qualify.product_category_change_view, name='product_category_change'),
    path('qualify/', qualify.qualify_queue_view, name='qualify_queue'),
    path('categories/', categories.categories_list_view, name='categories_list'),
    path('categories/new/', categories.category_create_view, name='category_create'),
    path('categories/<int:pk>/rename/', categories.category_rename_view, name='category_rename'),
    path('categories/<int:pk>/move/', categories.category_move_view, name='category_move'),
    path('categories/<int:pk>/reorder/', categories.category_reorder_view, name='category_reorder'),
    path('categories/<int:pk>/visibility/', categories.category_visibility_view, name='category_visibility'),
    path('categories/<int:pk>/delete/', categories.category_delete_view, name='category_delete'),
    path('products/<int:pk>/activate/', products.product_activate_view, name='product_activate'),
    path('products/<int:pk>/stop/', products.product_stop_view, name='product_stop'),

    path('orders/', cv.order_list_view, name='orders_list'),
    path('orders/<uuid:pk>/', cv.order_detail_view, name='order_detail'),
    path('payments/', cv.payment_list_view, name='payments_list'),
    path('payments/<int:pk>/', cv.payment_detail_view, name='payment_detail'),
    path('refunds/', cv.refund_list_view, name='refunds_list'),
    path('refunds/<uuid:pk>/', cv.refund_detail_view, name='refund_detail'),
    path('refunds/<uuid:pk>/approve/', cv.refund_approve_view, name='refund_approve'),
    path('refunds/<uuid:pk>/resume/', cv.refund_resume_view, name='refund_resume'),
    path('transfers/<int:pk>/release/', cv.transfer_release_view, name='transfer_release'),
    path('returns/', cv.return_list_view, name='returns_list'),
    path('returns/<int:pk>/', cv.return_detail_view, name='return_detail'),
    path('returns/<int:pk>/check/', cv.return_check_view, name='return_check'),
    path('returns/<int:pk>/approve/', cv.return_approve_view, name='return_approve'),
    path('returns/<int:pk>/reject/', cv.return_reject_view, name='return_reject'),
    path('returns/<int:pk>/refund/', cv.return_complete_view, name='return_complete'),
    path('attention/', cv.attention_view, name='attention'),
    path('attention/cancels/<uuid:pk>/resume/', cv.cancel_resume_view, name='cancel_resume'),
    path('ledger/', cv.ledger_list_view, name='ledger_list'),
    path('ledger/<uuid:pk>/', cv.ledger_order_view, name='ledger_order'),
    path('webhooks/', cv.webhook_list_view, name='webhooks_list'),
    path('webhooks/<int:pk>/', cv.webhook_detail_view, name='webhook_detail'),
    path('webhooks/<int:pk>/retry/', cv.webhook_retry_view, name='webhook_retry'),

    path('audit/', audit_views.audit_list_view, name='audit_list'),
    path('audit/export/', audit_views.audit_export_view, name='audit_export'),
]
