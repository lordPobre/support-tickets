from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.http import HttpResponse
from django.templatetags.static import static as static_url
from django.views.generic import RedirectView

from tickets.views import RateLimitedLoginView

urlpatterns = [
    path("admin/", admin.site.urls),
    # Va antes de auth.urls para reemplazar su login por uno con bloqueo por intentos
    path("accounts/login/", RateLimitedLoginView.as_view(), name="login"),
    path("accounts/", include("django.contrib.auth.urls")),
    path("health/", lambda request: HttpResponse("ok"), name="health"),
    # Los navegadores piden /favicon.ico aunque la página declare otro ícono
    path("favicon.ico", RedirectView.as_view(url=static_url("img/favicon-32.png"), permanent=True)),
    path("", include("tickets.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)