from django.urls import path, re_path
from . import views

app_name = 'idols'

urlpatterns = [
    path('', views.redirect_to_celestia_idols, name='list'),
    re_path(r'^.*$', views.redirect_to_celestia_idols, name='legacy_redirect'),
]
