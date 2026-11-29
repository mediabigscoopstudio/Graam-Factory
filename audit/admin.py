from django.contrib import admin

from .models import AuditLog


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ['created_at', 'action', 'target_model', 'target_id', 'actor']
    list_filter = ['action', 'target_model', 'target_app_label']
    search_fields = ['target_id', 'action', 'actor__email']
    readonly_fields = [
        'id',
        'actor',
        'action',
        'target_app_label',
        'target_model',
        'target_id',
        'before',
        'after',
        'note',
        'ip_hash',
        'created_at',
    ]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
