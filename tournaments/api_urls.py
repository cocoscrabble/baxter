"""``/api/v1/``: the public read-only API. Machine-facing, kept apart from the
site's own URLs because it carries a compatibility promise they do not."""

from django.urls import path

from . import api_views

app_name = "api_v1"

urlpatterns = [
    path("tournaments/", api_views.tournaments, name="tournaments"),
    path("tournaments/<str:public_id>/", api_views.tournament, name="tournament"),
]
