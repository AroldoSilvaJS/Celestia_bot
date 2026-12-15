from django.urls import path
from . import views
from . import celestia_views

app_name = 'core'

urlpatterns = [
    path('', views.main_menu, name='menu'),
    path('choose-role/', views.choose_role, name='choose_role'),
    path('admin-panel/', views.admin_panel, name='admin_panel'),
    path('salon-de-la-fama/', views.leaderboard, name='leaderboard'),
    path('profile/', views.my_profile, name='my_profile'),
    path('profile/pin-item/', views.toggle_pin_item, name='toggle_pin_item'),
    path('telegram-webhook/', views.telegram_webhook, name='telegram_webhook'),
    path('buzon/', views.notifications_inbox, name='inbox'),
    # Módulo de Gestión de Grupo — Celestia
    path('celestia/portal/', celestia_views.member_portal, name='celestia_portal'),
    path('celestia/idols/', celestia_views.idols_directory, name='celestia_idols'),
    path('celestia/staff/', celestia_views.staff_panel, name='celestia_staff'),
    path('celestia/entrevista/', celestia_views.interview_view, name='celestia_interview'),
    path('celestia/casino/', celestia_views.casino_view, name='celestia_casino'),
    path('celestia/estrellas/', celestia_views.stars_hub, name='celestia_stars'),
    path('celestia/casino/api/', celestia_views.casino_api, name='celestia_casino_api'),
    path('celestia/auth/verify/', celestia_views.telegram_auth_verify, name='celestia_auth_verify'),
]
