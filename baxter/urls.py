"""
URL configuration for baxter project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

from tournaments.pairing_diagram.views import PairingDiagramView
from tournaments.views.tournament import SyncTriggerView

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="tournament_list"), name="home"),
    path("admin/", admin.site.urls),
    path("accounts/", include("users.urls")),
    path("tournaments/", include("tournaments.urls")),
    # The ratings database asking for a sync after its feed changed. Machine-
    # facing, token-authenticated (tournaments.views.tournament.SyncTriggerView).
    path("api/sync/", SyncTriggerView.as_view(), name="sync_trigger"),
    # Public and unlinked for now: early testers are given the URL directly.
    path("pairing-diagram/", PairingDiagramView.as_view(), name="pairing_diagram"),
    # The public, read-only API (plans/PLAN_PUBLIC_API.md).
    path("api/v1/", include("tournaments.api_urls")),
]
