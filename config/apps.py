from django.contrib.admin.apps import AdminConfig


class AlamutAdminConfig(AdminConfig):
    default_site = "logistics.admin_site.AlamutAdminSite"

    def ready(self):
        super().ready()
        from django.contrib.auth.signals import user_logged_in
        from logistics.session_policy import set_login_deadline

        user_logged_in.connect(set_login_deadline, dispatch_uid="alamut.set_login_deadline")
