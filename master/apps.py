from django.apps import AppConfig


class MasterConfig(AppConfig):
    name = 'master'

    def ready(self):
        # Django admin is mounted on the master host only. It uses the same superuser test as
        # every other master page, so a staff user who is not a superuser cannot open it.
        from django.contrib import admin

        from accounts.permissions import is_master_user

        admin.site.has_permission = lambda request: is_master_user(request.user)
