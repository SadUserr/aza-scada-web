"""Entidades del modelo de datos del informe (apartado 6.2) – ROL y USUARIO viven en `cuentas`."""
import hashlib
import secrets
from datetime import time, timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.utils import timezone


class Receta(models.Model):
    """Tabla RECETA (6.2.3): producto (letra, espesor, acero, rendimiento km, ángulo ideal y tolerancias)."""
    codigo_letra = models.CharField("código / letra", max_length=6, default="A")
    nombre = models.CharField(max_length=100, unique=True)
    espesor_mm = models.FloatField("espesor (mm)")
    material = models.CharField(max_length=50)
    rendimiento_km = models.FloatField("rendimiento por palanquilla (km)", default=6.0)
    angulo_ideal = models.FloatField("ángulo ideal de salida (°)", null=True, blank=True)
    min_tol = models.FloatField("tolerancia mínima (°)")
    max_tol = models.FloatField("tolerancia máxima (°)")
    activo = models.BooleanField(default=True)      # se desactiva, nunca se borra (CU11 A2)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(espesor_mm__gt=0), name="ck_receta_espesor"),
            models.CheckConstraint(condition=Q(rendimiento_km__gt=0), name="ck_receta_rendimiento"),
            models.CheckConstraint(condition=Q(min_tol__gte=0, max_tol__lte=360, min_tol__lt=models.F("max_tol")),
                                   name="ck_receta_tolerancias"),
            models.CheckConstraint(
                condition=Q(angulo_ideal__isnull=True) | (Q(angulo_ideal__gte=models.F("min_tol")) & Q(angulo_ideal__lte=models.F("max_tol"))),
                name="ck_receta_angulo_ideal",
            ),
        ]

    def clean(self):
        self.codigo_letra = (self.codigo_letra or "").strip().upper()
        if not self.codigo_letra:
            raise ValidationError("El código/letra de receta es obligatorio (ej. A, B, TF6).")
        if self.espesor_mm is not None and self.espesor_mm <= 0:
            raise ValidationError("El espesor debe ser mayor que 0 mm.")
        if self.rendimiento_km is not None and self.rendimiento_km <= 0:
            raise ValidationError("El rendimiento por palanquilla debe ser mayor que 0 km.")
        if self.min_tol is None or self.max_tol is None:
            return
        if not (0 <= self.min_tol <= 360 and 0 <= self.max_tol <= 360):
            raise ValidationError("Las tolerancias deben estar entre 0° y 360°.")
        if self.min_tol >= self.max_tol:
            raise ValidationError("La tolerancia mínima debe ser menor que la máxima.")
        if self.angulo_ideal is not None and not (self.min_tol <= self.angulo_ideal <= self.max_tol):
            raise ValidationError("El ángulo ideal debe encontrarse dentro de la ventana de tolerancia.")

    def save(self, *args, **kwargs):
        self.codigo_letra = (self.codigo_letra or "A").strip().upper()
        if self.angulo_ideal is None and self.min_tol is not None and self.max_tol is not None:
            self.angulo_ideal = round((self.min_tol + self.max_tol) / 2.0, 2)
        super().save(*args, **kwargs)

    @property
    def ideal_calculado(self):
        if self.angulo_ideal is not None:
            return self.angulo_ideal
        return round((self.min_tol + self.max_tol) / 2.0, 2)

    def __str__(self):
        return f"[{self.codigo_letra}] {self.nombre} ({self.min_tol}°–{self.max_tol}°)"


class Lote(models.Model):
    """Tabla LOTE (6.2.4): todo lote requiere receta asociada y registra operador de inicio y término."""
    codigo = models.CharField(max_length=50, unique=True)
    receta = models.ForeignKey(Receta, on_delete=models.PROTECT, related_name="lotes")
    operador_inicio = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="lotes_iniciados"
    )
    operador_activo = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="lotes_activos"
    )
    operador_fin = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="lotes_finalizados"
    )
    fecha_inicio = models.DateTimeField(default=timezone.now)
    fecha_fin = models.DateTimeField(null=True, blank=True)
    cantidad = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(fecha_fin__isnull=True) | Q(fecha_fin__gte=models.F("fecha_inicio")),
                                              name="ck_lote_fechas")]

    @classmethod
    def generar_codigo(cls, receta, fecha=None) -> str:
        """Genera código único con letra de receta, fecha AAAAMMDD y correlativo: ej. A-20261116-01."""
        letra = (getattr(receta, "codigo_letra", "") or "A").strip().upper()
        dia = timezone.localdate(fecha) if fecha else timezone.localdate()
        prefijo = f"{letra}-{dia:%Y%m%d}-"
        n = cls.objects.filter(codigo__startswith=prefijo).count() + 1
        while cls.objects.filter(codigo=f"{prefijo}{n:02d}").exists():
            n += 1
        return f"{prefijo}{n:02d}"

    @classmethod
    def crear_con_codigo_seguro(cls, receta, **kwargs):
        """Crea un lote con código correlativo resistente a concurrencia (reintento atómico ante colisión)."""
        fecha = kwargs.get("fecha_inicio")
        ultimo_err = None
        for _ in range(15):
            cod = cls.generar_codigo(receta, fecha=fecha)
            try:
                with transaction.atomic():
                    return cls.objects.create(codigo=cod, receta=receta, **kwargs)
            except IntegrityError as exc:
                ultimo_err = exc
        raise ultimo_err or IntegrityError("No fue posible asignar un código correlativo único.")

    @property
    def abierto(self):
        return self.fecha_fin is None

    def __str__(self):
        return self.codigo


class EstadoInspeccion(models.Model):
    """Catálogo ESTADO_INSPECCION (6.2.9): Aprobado, Rechazado, Sin Receta (datos semilla en la migración 0002)."""
    nombre = models.CharField(max_length=20, unique=True)

    def __str__(self):
        return self.nombre


class Turno(models.Model):
    """Catálogo TURNO (6.2.10). Los rangos horarios son un supuesto a validar con la contraparte."""
    nombre = models.CharField(max_length=20, unique=True)
    hora_inicio = models.TimeField()
    hora_fin = models.TimeField()

    def incluye(self, h: time) -> bool:
        if self.hora_inicio < self.hora_fin:
            return self.hora_inicio <= h < self.hora_fin
        return h >= self.hora_inicio or h < self.hora_fin      # turno que cruza medianoche

    @classmethod
    def para(cls, dt):
        h = timezone.localtime(dt).time()
        return next((t for t in cls.objects.all() if t.incluye(h)), None)

    def __str__(self):
        return f"{self.nombre} ({self.hora_inicio:%H:%M}–{self.hora_fin:%H:%M})"


class RegistroInspeccion(models.Model):
    """Tabla REGISTRO_INSPECCION (6.2.5). `metricas` guarda el metricas.json de la ráfaga (JSONB en PostgreSQL)."""
    APROBADO, RECHAZADO, SIN_RECETA = "Aprobado", "Rechazado", "Sin Receta"
    lote = models.ForeignKey(Lote, on_delete=models.PROTECT, related_name="inspecciones")
    id_batch = models.CharField(max_length=50)
    fecha = models.DateTimeField(default=timezone.now)
    angulo = models.FloatField()
    receta = models.ForeignKey(Receta, null=True, blank=True, on_delete=models.PROTECT, related_name="inspecciones")
    limite_min = models.FloatField(null=True, blank=True)    # copia de los límites usados al evaluar
    limite_max = models.FloatField(null=True, blank=True)
    estado = models.ForeignKey(EstadoInspeccion, on_delete=models.PROTECT, related_name="inspecciones")
    turno = models.ForeignKey(Turno, null=True, blank=True, on_delete=models.PROTECT, related_name="inspecciones")
    operador = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT)
    carpeta = models.CharField(max_length=255, blank=True, default="")   # ruta a las imágenes de la ráfaga
    metricas = models.JSONField(null=True, blank=True)                   # dato semiestructurado (5.6)
    # Trazabilidad de revisión / reclasificación administrativa (conservando veredicto original)
    estado_original = models.ForeignKey(EstadoInspeccion, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    revisado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="inspecciones_revisadas"
    )
    fecha_revision = models.DateTimeField(null=True, blank=True)
    justificacion_revision = models.TextField(max_length=500, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["lote", "id_batch"], name="uq_inspeccion_lote_batch"),
            models.CheckConstraint(condition=Q(angulo__gte=0, angulo__lte=360), name="ck_angulo_0_360"),
        ]
        indexes = [
            models.Index(fields=["fecha"], name="idx_inspeccion_fecha"),
            models.Index(fields=["lote", "fecha"], name="idx_inspeccion_lote"),
            models.Index(fields=["estado"], name="idx_inspeccion_estado"),
            models.Index(fields=["estado", "fecha"], name="idx_inspeccion_estado_fecha"),
            models.Index(fields=["operador", "fecha"], name="idx_inspeccion_op_fecha"),
        ]
        ordering = ["-fecha", "-id"]

    @property
    def codigo(self):
        return f"INS-{self.pk:04d}"

    @property
    def estado_nombre(self):
        return self.estado.nombre if self.estado_id else ""

    def guia_operativa(self):
        """Recomendación operativa para el siguiente batch (Adelantar / Mantener / Retrasar)."""
        if self.limite_min is None or self.limite_max is None:
            return {
                "accion": "SIN RECETA",
                "icono": "◌",
                "clase": "info",
                "delta": None,
                "detalle": "Sin banda de tolerancia asignada para orientar el ajuste.",
            }
        if self.angulo < self.limite_min:
            delta = round(self.limite_min - self.angulo, 2)
            return {
                "accion": "ADELANTAR SIGUIENTE BATCH",
                "icono": "⏩",
                "clase": "bad",
                "delta": -delta,
                "detalle": f"Salida {delta}° bajo el mínimo ({self.limite_min}°). Adelantar el siguiente batch.",
            }
        if self.angulo > self.limite_max:
            delta = round(self.angulo - self.limite_max, 2)
            return {
                "accion": "RETRASAR SIGUIENTE BATCH",
                "icono": "⏪",
                "clase": "bad",
                "delta": delta,
                "detalle": f"Salida {delta}° sobre el máximo ({self.limite_max}°). Retrasar el siguiente batch.",
            }
        return {
            "accion": "MANTENER RITMO",
            "icono": "✓",
            "clase": "ok",
            "delta": 0.0,
            "detalle": f"Dentro de banda ({self.limite_min}°–{self.limite_max}°). Mantener cadencia actual.",
        }


class Observacion(models.Model):
    """Tabla OBSERVACION (6.2.6)."""
    TIPOS = [("nota", "Nota"), ("alerta", "Alerta"), ("correccion", "Corrección")]
    registro = models.ForeignKey(RegistroInspeccion, on_delete=models.PROTECT, related_name="observaciones")
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    fecha = models.DateTimeField(auto_now_add=True)
    tipo = models.CharField(max_length=30, choices=TIPOS)
    descripcion = models.TextField(max_length=500)

    class Meta:
        ordering = ["fecha"]


class Alarma(models.Model):
    """Tabla ALARMA (6.2.7). Incluye deriva de proceso (3 rechazos) y alertas de seguridad para Supervisor."""
    CRITICA, INFORMATIVA = "critica", "informativa"
    RECUPERACION = "solicitud_recuperacion"
    DERIVA = "deriva_proceso"
    SEGURIDAD_ACCESO = "seguridad_acceso"
    TIPOS = ["rechazado", DERIVA, "sin_receta", "dato_invalido", "token_invalido", SEGURIDAD_ACCESO, RECUPERACION]
    fecha = models.DateTimeField(default=timezone.now)
    nivel = models.CharField(max_length=15, choices=[(CRITICA, "Crítica"), (INFORMATIVA, "Informativa")])
    tipo = models.CharField(max_length=40, choices=[(t, t) for t in TIPOS])
    descripcion = models.TextField()
    registro = models.ForeignKey(RegistroInspeccion, null=True, blank=True, on_delete=models.PROTECT, related_name="alarmas")
    lote = models.ForeignKey(Lote, null=True, blank=True, on_delete=models.PROTECT, related_name="alarmas")
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                related_name="solicitudes")
    atendida = models.BooleanField(default=False)

    class Meta:
        ordering = ["-fecha", "-id"]

    @classmethod
    def de_proceso(cls):
        """Alarmas operacionales visibles para el Operador (excluye seguridad de acceso y recuperación)."""
        return cls.objects.exclude(tipo__in=[cls.RECUPERACION, cls.SEGURIDAD_ACCESO])

    @classmethod
    def de_seguridad(cls):
        """Alertas de bloqueos e intentos fallidos reiterados visibles en tiempo real para el Supervisor."""
        return cls.objects.filter(tipo=cls.SEGURIDAD_ACCESO)


class TokenApi(models.Model):
    """Tabla TOKEN_API (6.2.8) con soporte de expiración y rotación periódica."""
    DIAS_VIGENCIA_DEFECTO = 90
    nombre = models.CharField(max_length=100)
    token_hash = models.CharField(max_length=255, unique=True)   # el token en claro se muestra una sola vez
    activo = models.BooleanField(default=True)
    fecha_creacion = models.DateTimeField(auto_now_add=True)
    fecha_expiracion = models.DateTimeField(null=True, blank=True)
    creado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    @property
    def expirado(self) -> bool:
        return bool(self.fecha_expiracion and self.fecha_expiracion <= timezone.now())

    @property
    def vigente(self) -> bool:
        return bool(self.activo and not self.expirado)

    @property
    def dias_restantes(self):
        if not self.fecha_expiracion:
            return None
        delta = self.fecha_expiracion - timezone.now()
        return max(0, delta.days + (1 if delta.seconds > 0 and delta.days >= 0 else 0))

    @staticmethod
    def hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()   # token aleatorio de 256 bits: SHA-256 basta

    @classmethod
    def crear(cls, nombre, creado_por, dias_vigencia=DIAS_VIGENCIA_DEFECTO):
        token = secrets.token_urlsafe(32)
        exp = timezone.now() + timedelta(days=int(dias_vigencia)) if dias_vigencia else None
        obj = cls.objects.create(nombre=nombre, token_hash=cls.hash(token), creado_por=creado_por, fecha_expiracion=exp)
        return obj, token

    @classmethod
    def rotar(cls, anterior, creado_por, dias_vigencia=DIAS_VIGENCIA_DEFECTO):
        """Revoca atómicamente el token previo y emite uno nuevo vigente para la misma estación."""
        with transaction.atomic():
            anterior.activo = False
            anterior.save(update_fields=["activo"])
            return cls.crear(anterior.nombre, creado_por, dias_vigencia=dias_vigencia)


class RegistroAuditoria(models.Model):
    """Bitácora inmutable de acciones realizadas por cada usuario en el sistema."""
    fecha = models.DateTimeField(default=timezone.now, db_index=True)
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="auditorias"
    )
    usuario_nombre = models.CharField(max_length=150)
    rol_nombre = models.CharField(max_length=50, blank=True, default="")
    modulo = models.CharField(max_length=40, db_index=True)
    accion = models.CharField(max_length=80)
    detalle = models.TextField(blank=True, default="")
    ip = models.CharField(max_length=45, blank=True, default="")

    class Meta:
        ordering = ["-fecha", "-id"]
        indexes = [
            models.Index(fields=["modulo", "fecha"], name="idx_audit_modulo_fecha"),
            models.Index(fields=["usuario", "fecha"], name="idx_audit_usuario_fecha"),
        ]

    def __str__(self):
        return f"{self.fecha:%Y-%m-%d %H:%M} · {self.usuario_nombre} · {self.accion}"
