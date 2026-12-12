from django.conf import settings
from django.utils import timezone


LOGIN_DEADLINE = "login_deadline"


def set_login_deadline(sender, request, user, **kwargs):
    if request is not None:
        request.session[LOGIN_DEADLINE] = (
            timezone.now().timestamp() + settings.REMEMBER_SESSION_AGE
        )


def session_expired(session, user):
    now = timezone.now().timestamp()
    deadline = session.get(LOGIN_DEADLINE)
    if deadline is None:
        if user.last_login is None:
            return True
        deadline = user.last_login.timestamp() + settings.REMEMBER_SESSION_AGE
        if now < deadline:
            session[LOGIN_DEADLINE] = deadline
    return now >= deadline
