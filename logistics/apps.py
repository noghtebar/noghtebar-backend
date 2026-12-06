from django.apps import AppConfig


class LogisticsConfig(AppConfig):
    name = "logistics"
    verbose_name = "عملیات نقطه بار"

    def ready(self):
        from . import push  # noqa: F401
