from urllib.parse import parse_qs, urlsplit

from django.conf import settings


LOOPBACK = {"localhost", "127.0.0.1", "::1"}
PANEL_ROLES = {
    "owner": "owner",
    "driver": "driver",
    "inspector": "inspector",
    "admin": "operator",
    "operator": "operator",
    "django-admin": "operator",
}


def enabled(host):
    return (
        settings.DEBUG
        and not settings.MULTI_APP
        and urlsplit(settings.APP_PUBLIC_URL).hostname in LOOPBACK
        and urlsplit("//" + host).hostname in LOOPBACK
    )


def scoped_cookie(name, role):
    return f"{name}_{role}"


def select_cookies(cookies, role, *names):
    for name in names:
        value = cookies.get(scoped_cookie(name, role))
        if value is None:
            cookies.pop(name, None)
        else:
            cookies[name] = value


class LocalPanelCookies:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        if not path.startswith(("/api/", "/django-admin/")) or not enabled(request.get_host()):
            return self.get_response(request)
        if path.startswith("/django-admin/"):
            role = "operator"
        else:
            role = PANEL_ROLES.get(request.headers.get("X-Alamut-Panel"))
            if not role:
                try:
                    referrer = urlsplit(request.headers.get("Referer", ""))
                    if referrer.hostname in LOOPBACK:
                        role = PANEL_ROLES.get(referrer.path.split("/")[1])
                except (ValueError, IndexError):
                    pass
        if not role:
            return self.get_response(request)
        request.portal_role = role
        names = (settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME)
        select_cookies(request.COOKIES, role, *names)
        response = self.get_response(request)
        for name in names:
            if name in response.cookies:
                cookie = response.cookies.pop(name)
                scoped = scoped_cookie(name, role)
                response.cookies[scoped] = cookie.value
                response.cookies[scoped].update(cookie)
        return response


class LocalPanelSocketCookies:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        host = dict(scope["headers"]).get(b"host", b"").decode("latin-1")
        if enabled(host):
            query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            role = PANEL_ROLES.get(query.get("panel", [""])[0])
            if role:
                scope = {**scope, "local_panel_role": role, "cookies": dict(scope["cookies"])}
                select_cookies(scope["cookies"], role, settings.SESSION_COOKIE_NAME)
        return await self.app(scope, receive, send)
