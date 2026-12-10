from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", views.login_view, name="login"),
    path("login/captcha.svg", views.captcha_svg, name="login_captcha_svg"),
    path("logout/", views.logout_view, name="logout"),
    path("recuperar/", views.recuperar, name="recuperar"),
    path("recuperar/confirmar/<uidb64>/<token>/", views.recuperar_confirmar, name="recuperar_confirmar"),
    path("cambiar-password/", views.cambiar_password, name="cambiar_password"),
    path("acerca-de/", views.acerca_de, name="acerca_de"),
]
