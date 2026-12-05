from django.urls import path

from accounts.views import logout_view, unauthorized_view

from . import auth_views, onboarding, products, views

urlpatterns = [
    path('', views.index_view, name='index'),
    path('login/', views.login_view, name='login'),
    path('logout/', logout_view, name='logout'),
    path('unauthorized/', unauthorized_view, name='unauthorized'),
    path('login/forgot/', auth_views.forgot_password_view, name='forgot_password'),
    path('login/reset/<uidb64>/<token>/', auth_views.reset_password_view, name='reset_password'),
    path('signup/', auth_views.signup_view, name='signup'),
    path('signup/verify/<token>/', auth_views.verify_email_view, name='verify_email'),
    path('notifications/', auth_views.notifications_view, name='notifications'),
    path('dashboard/', views.dashboard_view, name='dashboard'),
    path('onboarding/', onboarding.onboarding_view, name='onboarding'),
    path('onboarding/profile/', onboarding.profile_view, name='onboarding_profile'),
    path('onboarding/categories/', onboarding.categories_view, name='onboarding_categories'),
    path('onboarding/categories/apply/', onboarding.category_apply_view, name='category_apply'),
    path('onboarding/categories/<int:pk>/submit/', onboarding.category_submit_view, name='category_submit'),
    path('onboarding/documents/', onboarding.documents_view, name='onboarding_documents'),
    path('onboarding/documents/upload/', onboarding.document_upload_view, name='document_upload'),
    path('onboarding/confirm/', onboarding.confirm_view, name='onboarding_confirm'),
    path('onboarding/verify/', onboarding.verify_view, name='onboarding_verify'),
    path('onboarding/verify/resend/', onboarding.resend_code_view, name='onboarding_resend'),
    path('onboarding/welcome/', onboarding.welcome_view, name='onboarding_welcome'),
    path('onboarding/welcome/start/', onboarding.welcome_start_view, name='onboarding_start'),
    path('onboarding/reopen/', onboarding.reopen_view, name='reopen'),
    path('update/', onboarding.update_info_view, name='update_info'),
    path('update/send/', onboarding.resubmit_view, name='update_send'),
    path('documents/', onboarding.seller_documents_view, name='seller_documents'),
    path('products/', products.product_list_view, name='products_list'),
    path('products/new/', products.product_create_view, name='product_create'),
    path('products/<int:pk>/', products.product_detail_view, name='product_detail'),
    path('products/<int:pk>/step/<int:step>/', products.product_step_view, name='product_step'),
    path('products/<int:pk>/variants/save/', products.variant_save_view, name='variant_save'),
    path('products/<int:pk>/images/add/', products.image_add_view, name='image_add'),
    path('products/<int:pk>/images/<int:image_pk>/primary/', products.image_primary_view, name='image_primary'),
    path('products/<int:pk>/images/<int:image_pk>/remove/', products.image_remove_view, name='image_remove'),
    path('products/<int:pk>/submit/', products.product_submit_view, name='product_submit'),
    path('products/<int:pk>/publish/', products.product_publish_view, name='product_publish'),
]
