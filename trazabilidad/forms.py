from django import forms
from cuentas.models import ConfiguracionSeguridad, Rol, Usuario
from .models import Lote, Observacion, Receta


class RecetaForm(forms.ModelForm):
    codigo_letra = forms.CharField(max_length=6, required=False, label="Código / Letra de receta")
    rendimiento_km = forms.FloatField(min_value=0.1, initial=6.0, required=False, label="Rendimiento palanquilla (km)")
    angulo_ideal = forms.FloatField(min_value=0.0, max_value=360.0, required=False, label="Ángulo ideal de salida (°)")

    class Meta:
        model = Receta
        fields = ["codigo_letra", "nombre", "espesor_mm", "material", "rendimiento_km", "angulo_ideal", "min_tol", "max_tol"]

    def clean_codigo_letra(self):
        val = (self.cleaned_data.get("codigo_letra") or "").strip().upper()
        if not val:
            return (self.instance.codigo_letra if self.instance and self.instance.pk else "A") or "A"
        return val

    def clean_rendimiento_km(self):
        val = self.cleaned_data.get("rendimiento_km")
        if val is None:
            return getattr(self.instance, "rendimiento_km", 6.0) or 6.0
        return val


class LoteForm(forms.ModelForm):
    codigo = forms.CharField(max_length=50, required=False, label="Código del lote")
    receta = forms.ModelChoiceField(Receta.objects.none(), required=True, empty_label=None)
    operador_inicio = forms.ModelChoiceField(
        Usuario.objects.none(), required=False, empty_label="Sin asignar (lo inicia el operador en línea)"
    )

    class Meta:
        model = Lote
        fields = ["codigo", "receta", "operador_inicio", "cantidad"]

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fields["receta"].queryset = Receta.objects.filter(activo=True).order_by("codigo_letra", "nombre")
        self.fields["operador_inicio"].queryset = Usuario.objects.filter(
            is_active=True, rol__nombre=Rol.OPERADOR
        ).order_by("username")

    def clean_codigo(self):
        c = (self.cleaned_data.get("codigo") or "").strip()
        if c and Lote.objects.filter(codigo=c).exists():
            raise forms.ValidationError("Ya existe un Lote con este código.")
        return c

    def save(self, commit=True):
        inst = super().save(commit=False)
        if inst.operador_inicio and not inst.operador_activo:
            inst.operador_activo = inst.operador_inicio
        if not inst.codigo:
            if commit:
                return Lote.crear_con_codigo_seguro(
                    inst.receta,
                    operador_inicio=inst.operador_inicio,
                    operador_activo=inst.operador_activo,
                    cantidad=inst.cantidad,
                )
            inst.codigo = Lote.generar_codigo(inst.receta)
        if commit:
            inst.save()
        return inst


class UsuarioForm(forms.Form):
    nombre_completo = forms.CharField(max_length=150)
    username = forms.CharField(max_length=100)
    email = forms.EmailField(max_length=254, required=True, label="Correo electrónico")
    rol = forms.ModelChoiceField(Rol.objects.all(), empty_label=None)

    def clean_username(self):
        u = self.cleaned_data["username"].strip()
        if Usuario.objects.filter(username=u).exists():
            raise forms.ValidationError("El nombre de usuario ya existe.")
        return u

    def clean_email(self):
        em = self.cleaned_data["email"].strip().lower()
        if Usuario.objects.filter(email__iexact=em).exists():
            raise forms.ValidationError("Ya existe una cuenta registrada con ese correo electrónico.")
        return em


class ConfigSeguridadForm(forms.ModelForm):
    max_intentos_fallidos = forms.IntegerField(
        min_value=ConfiguracionSeguridad.MIN_INTENTOS,
        max_value=ConfiguracionSeguridad.MAX_INTENTOS,
        label="Límite de intentos fallidos",
    )
    minutos_bloqueo = forms.IntegerField(
        min_value=ConfiguracionSeguridad.MIN_BLOQUEO,
        max_value=ConfiguracionSeguridad.MAX_BLOQUEO,
        label="Duración del bloqueo (min)",
    )
    login_rate_limit = forms.IntegerField(
        min_value=ConfiguracionSeguridad.MIN_LOGIN_RL,
        max_value=ConfiguracionSeguridad.MAX_LOGIN_RL,
        required=False,
        label="Límite de intentos / min por IP (Rate Limit)",
    )
    captcha_activo = forms.BooleanField(
        required=False,
        label="Exigir CAPTCHA en inicio de sesión",
    )

    class Meta:
        model = ConfiguracionSeguridad
        fields = ["max_intentos_fallidos", "minutos_bloqueo", "login_rate_limit", "captcha_activo"]

    def clean_login_rate_limit(self):
        val = self.cleaned_data.get("login_rate_limit")
        if val is None:
            return getattr(self.instance, "login_rate_limit", 20) or 20
        return val


class ObservacionForm(forms.ModelForm):
    descripcion = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}))

    class Meta:
        model = Observacion
        fields = ["tipo", "descripcion"]

    def clean_descripcion(self):
        d = self.cleaned_data["descripcion"].strip()
        if not d:
            raise forms.ValidationError("La descripción no puede estar vacía.")
        return d


class TokenForm(forms.Form):
    nombre = forms.CharField(max_length=100, label="Estación de captura (ej. Cámara línea 1, Nodo Jetson)")
    dias_vigencia = forms.IntegerField(
        min_value=1,
        max_value=365,
        initial=90,
        required=False,
        label="Vigencia antes de rotación (días)",
    )

    def clean_dias_vigencia(self):
        return self.cleaned_data.get("dias_vigencia") or 90
