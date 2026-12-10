from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models import Q
from django.utils import timezone


class Rol(models.Model):
    """Tabla ROL (6.2.1): Operador, Supervisor, Administrador."""
    OPERADOR, SUPERVISOR, ADMINISTRADOR = "Operador", "Supervisor", "Administrador"
    nombre = models.CharField(max_length=50, unique=True)

    def __str__(self):
        return self.nombre


class Usuario(AbstractUser):
    """Tabla USUARIO (6.2.2). `is_active` cumple el rol del campo `activo`.
    La contraseña queda en `password` como hash PBKDF2 con sal (nunca en claro)."""
    first_name = None
    last_name = None
    nombre_completo = models.CharField(max_length=150)
    rol = models.ForeignKey(Rol, on_delete=models.PROTECT, related_name="usuarios")
    cambio_obligatorio = models.BooleanField(default=True)
    intentos_fallidos = models.PositiveIntegerField(default=0)
    bloqueado_hasta = models.DateTimeField(null=True, blank=True)
    ultimo_acceso = models.DateTimeField(null=True, blank=True)

    @property
    def rol_nombre(self):
        return self.rol.nombre if self.rol_id else ""

    @property
    def bloqueado(self):
        return bool(self.bloqueado_hasta and self.bloqueado_hasta > timezone.now())

    def __str__(self):
        return self.nombre_completo or self.username


class ConfiguracionSeguridad(models.Model):
    """Tabla paramétrica de seguridad editable por el Administrador (registro único pk=1)."""
    MIN_INTENTOS, MAX_INTENTOS = 3, 15
    MIN_BLOQUEO, MAX_BLOQUEO = 1, 120
    MIN_LOGIN_RL, MAX_LOGIN_RL = 5, 100

    max_intentos_fallidos = models.PositiveSmallIntegerField(default=5)
    minutos_bloqueo = models.PositiveSmallIntegerField(default=15)
    login_rate_limit = models.PositiveSmallIntegerField(default=20)
    captcha_activo = models.BooleanField(default=True)
    actualizado_en = models.DateTimeField(auto_now=True)
    actualizado_por = models.ForeignKey(
        Usuario, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(max_intentos_fallidos__gte=3, max_intentos_fallidos__lte=15),
                name="ck_seguridad_max_intentos",
            ),
            models.CheckConstraint(
                condition=Q(minutos_bloqueo__gte=1, minutos_bloqueo__lte=120),
                name="ck_seguridad_min_bloqueo",
            ),
            models.CheckConstraint(
                condition=Q(login_rate_limit__gte=5, login_rate_limit__lte=100),
                name="ck_seguridad_login_rl",
            ),
        ]

    @classmethod
    def actual(cls):
        obj, _ = cls.objects.get_or_create(
            pk=1,
            defaults={
                "max_intentos_fallidos": getattr(settings, "MAX_INTENTOS_FALLIDOS", 5),
                "minutos_bloqueo": getattr(settings, "MINUTOS_BLOQUEO", 15),
                "login_rate_limit": getattr(settings, "LOGIN_RATE_LIMIT", 20),
                "captcha_activo": True,
            },
        )
        return obj

    def __str__(self):
        return (
            f"Máx. {self.max_intentos_fallidos} intentos / {self.minutos_bloqueo} min bloqueo · "
            f"RL {self.login_rate_limit}/min · CAPTCHA {'ON' if self.captcha_activo else 'OFF'}"
        )
