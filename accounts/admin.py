from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.core.exceptions import PermissionDenied, ValidationError

from . import seller_states as states
from .purge import PurgeAdminMixin
from .models import ConsentRecord, CustomerProfile, SellerProfile, StaffProfile, User
from .services import transition_seller


@admin.register(User)
class UserAdmin(PurgeAdminMixin, DjangoUserAdmin):
    ordering = ['email']
    list_display = ['email', 'first_name', 'last_name', 'is_active', 'is_staff', 'is_superuser']
    search_fields = ['email', 'first_name', 'last_name']
    readonly_fields = ['date_joined', 'last_login', 'last_login_at']

    fieldsets = (
        (None, {'fields': ('email', 'password')}),
        ('Personal info', {'fields': ('first_name', 'last_name', 'avatar_url')}),
        ('Google', {'fields': ('google_sub', 'email_verified')}),
        (
            'Permissions',
            {'fields': ('is_active', 'is_staff', 'is_superuser', 'groups', 'user_permissions')},
        ),
        ('Important dates', {'fields': ('last_login', 'date_joined', 'last_login_at')}),
    )
    add_fieldsets = (
        (None, {'classes': ('wide',), 'fields': ('email', 'password1', 'password2')}),
    )


@admin.register(CustomerProfile)
class CustomerProfileAdmin(admin.ModelAdmin):
    list_display = ['user', 'created_at']
    search_fields = ['user__email']


def _run_seller_transition(modeladmin, request, queryset, to_status):
    """Apply one approval transition to each selected seller, via the service."""
    moved, refused = 0, 0
    for profile in queryset:
        try:
            transition_seller(profile, to_status, actor=request.user, request=request)
            moved += 1
        except (PermissionDenied, ValidationError):
            refused += 1
    if moved:
        modeladmin.message_user(request, f'{moved} seller(s) moved to {to_status}.', messages.SUCCESS)
    if refused:
        modeladmin.message_user(
            request, f'{refused} seller(s) could not be moved to {to_status}.', messages.WARNING
        )


@admin.register(SellerProfile)
class SellerProfileAdmin(PurgeAdminMixin, admin.ModelAdmin):
    list_display = ['user', 'approval_status', 'entity_type', 'pan_masked', 'approved_at', 'created_at']
    list_filter = ['approval_status', 'entity_type']
    search_fields = ['user__email', 'business_name']
    # Status is changed only through the approval actions below, which call
    # transition_seller. Raw PAN is never shown; only the masked value.
    readonly_fields = [
        'user',
        'approval_status',
        'approved_at',
        'approved_by',
        'pan_masked',
        'phone_verified_at',
        'created_at',
        'updated_at',
    ]
    exclude = ['pan', 'onboarding_state']
    actions = ['mark_under_review', 'approve_sellers', 'reject_sellers', 'suspend_sellers']

    @admin.action(description='Move to under review')
    def mark_under_review(self, request, queryset):
        _run_seller_transition(self, request, queryset, states.UNDER_REVIEW)

    @admin.action(description='Approve selected sellers')
    def approve_sellers(self, request, queryset):
        _run_seller_transition(self, request, queryset, states.APPROVED)

    @admin.action(description='Reject selected sellers')
    def reject_sellers(self, request, queryset):
        _run_seller_transition(self, request, queryset, states.REJECTED)

    @admin.action(description='Suspend selected sellers')
    def suspend_sellers(self, request, queryset):
        _run_seller_transition(self, request, queryset, states.SUSPENDED)

    def has_add_permission(self, request):
        return False


@admin.register(ConsentRecord)
class ConsentRecordAdmin(admin.ModelAdmin):
    list_display = ['user', 'purpose', 'granted', 'policy_version', 'source', 'granted_at']
    list_filter = ['purpose', 'granted', 'source']
    search_fields = ['user__email']

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StaffProfile)
class StaffProfileAdmin(admin.ModelAdmin):
    list_display = ['user', 'role', 'created_at']
    list_filter = ['role']
    search_fields = ['user__email']
