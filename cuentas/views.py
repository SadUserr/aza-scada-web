import logging
from datetime import timedelta
from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.tokens import default_token_generator
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.views.decorators.http import require_GET, require_http_methods

from .captcha import generar_captcha, validar_captcha
from .models import ConfiguracionSeguridad, Usuario
from .politica import validar_politica
from trazabilidad.auditoria import client_ip, registrar_auditoria

log = logging.getLogger("aza.seguridad")
MSG_RECUPERACION = (
    "Si el correo ingresado corresponde a una cuenta activa, enviamos un enlace de recuperación "
    "válido por 30 minutos. Revisa tu bandeja de entrada o correo no deseado."
)


def _ip(request):
    return client_ip(request) or request.META.get("REMOTE_ADDR", "?")


MSG_GENERICO = "Usuario o contraseña incorrectos. Verifica tus datos e intenta nuevamente."
HOME = {"Operador": "op_inspeccion", "Supervisor": "sup_dashboard", "Administrador": "adm_usuarios"}


def home(request):
    if not request.user.is_authenticated:
        return redirect("login")
    return redirect(HOME.get(request.user.rol_nombre, "login"))


def _notificar_seguridad_supervisor(nivel, descripcion, usuario=None):
    """Registra una alerta de seguridad visible en tiempo real para el Supervisor (deduplicada 60 s)."""
    from trazabilidad.models import Alarma
    desde = timezone.now() - timedelta(seconds=60)
    if nivel == Alarma.INFORMATIVA and Alarma.objects.filter(
        tipo=Alarma.SEGURIDAD_ACCESO, usuario=usuario, descripcion=descripcion, fecha__gte=desde
    ).exists():
        return
    Alarma.objects.create(nivel=nivel, tipo=Alarma.SEGURIDAD_ACCESO, descripcion=descripcion, usuario=usuario)


def _captcha_requerido(cfg) -> bool:
    return bool(getattr(settings, "CAPTCHA_ENABLED", True) and cfg.captcha_activo)


def _render_login(request, cfg, extra=None, status=200):
    ctx = {"captcha_activo": _captcha_requerido(cfg)}
    if ctx["captcha_activo"]:
        ctx["captcha_svg"] = generar_captcha(request)
    if extra:
        ctx.update(extra)
    return render(request, "login.html", ctx, status=status)


@require_GET
def captcha_svg(request):
    """Refresca el desafío CAPTCHA SVG en sesión sin recargar la página."""
    svg = generar_captcha(request)
    resp = HttpResponse(svg, content_type="image/svg+xml; charset=utf-8")
    resp["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp


@require_GET
def acerca_de(request):
    """Sección Acerca de: versión, autoría del equipo, cliente industrial y arquitectura."""
    cfg = ConfiguracionSeguridad.actual()
    return render(request, "acerca_de.html", {"cfg_seguridad": cfg})


@require_http_methods(["GET", "POST"])
def login_view(request):
    """CU01 – Autenticarse con Rate Limit por IP, CAPTCHA offline, bloqueo paramétrico y alertas al Supervisor."""
    from trazabilidad.models import Alarma

    cfg = ConfiguracionSeguridad.actual()
    if request.method == "POST":
        # 1) Rate Limiting por IP real contra fuerza bruta / scripts automatizados
        ip = _ip(request)
        rl_key = f"login-rl-{ip}"
        cache.add(rl_key, 0, 60)
        if cache.incr(rl_key) > cfg.login_rate_limit:
            log.warning("rate limit excedido en /login/ desde %s (>%s/min)", ip, cfg.login_rate_limit)
            registrar_auditoria(
                "Autenticación",
                "Rate limit en login (429)",
                f"IP {ip} superó {cfg.login_rate_limit} intentos/min en inicio de sesión",
                request=request,
                usuario_nombre="Anónimo",
            )
            _notificar_seguridad_supervisor(
                Alarma.CRITICA,
                f"Posible ataque de fuerza bruta en /login/ desde IP {ip} (superó {cfg.login_rate_limit} intentos/min).",
            )
            return _render_login(
                request,
                cfg,
                {"error": "Demasiados intentos desde tu dirección de origen. Espera un minuto e intenta nuevamente."},
                status=429,
            )

        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        if not username or not password:                                   # paso 3
            return _render_login(request, cfg, {"error": "Completa usuario y contraseña."})

        # 2) Validación CAPTCHA offline (anti-bots)
        if _captcha_requerido(cfg) and not validar_captcha(request, request.POST.get("captcha", "")):
            log.warning("CAPTCHA inválido en login para '%s' desde %s", username[:100], ip)
            registrar_auditoria(
                "Autenticación",
                "CAPTCHA inválido",
                f"Verificación CAPTCHA fallida para usuario '{username[:100]}'",
                request=request,
                usuario_nombre=username[:100],
            )
            return _render_login(
                request,
                cfg,
                {"error": "Verificación CAPTCHA incorrecta. Resuelve la operación e intenta nuevamente.", "username_prev": username},
            )

        user = Usuario.objects.filter(username=username).first()
        if user and user.bloqueado:                                        # A4
            log.warning("login rechazado: cuenta bloqueada (%s) desde %s", username, ip)
            registrar_auditoria("Autenticación", "Login bloqueado",
                                f"Intento rechazado: cuenta '{username}' bloqueada temporalmente",
                                request=request, usuario=user, usuario_nombre=user.username)
            return _render_login(
                request,
                cfg,
                {"error": "Acceso bloqueado temporalmente. Solicita habilitación rápida a tu Supervisor de turno o intenta más tarde."},
            )
        ok = bool(user and user.check_password(password))                  # paso 4 (hash con sal)
        if not user:
            Usuario().set_password(password)                               # iguala tiempos (anti-enumeración)
        if not ok:                                                         # A1: mensaje genérico
            if user:
                user.intentos_fallidos += 1
                if user.intentos_fallidos >= cfg.max_intentos_fallidos:
                    user.bloqueado_hasta = timezone.now() + timedelta(minutes=cfg.minutos_bloqueo)
                    user.intentos_fallidos = 0
                    log.warning("cuenta %s bloqueada %s min tras %s intentos fallidos",
                                username, cfg.minutos_bloqueo, cfg.max_intentos_fallidos)
                    registrar_auditoria(
                        "Autenticación",
                        "Bloqueo por intentos fallidos",
                        f"Cuenta '{username}' bloqueada {cfg.minutos_bloqueo} min (límite: {cfg.max_intentos_fallidos} intentos)",
                        request=request, usuario=user, usuario_nombre=user.username,
                    )
                    _notificar_seguridad_supervisor(
                        Alarma.CRITICA,
                        f"Cuenta '{user.username}' ({user.nombre_completo}) bloqueada por {cfg.minutos_bloqueo} min "
                        f"tras alcanzar {cfg.max_intentos_fallidos} intentos fallidos desde IP {ip}.",
                        usuario=user,
                    )
                elif user.intentos_fallidos >= max(2, cfg.max_intentos_fallidos - 1):
                    _notificar_seguridad_supervisor(
                        Alarma.INFORMATIVA,
                        f"Intentos fallidos reiterados en cuenta '{user.username}' "
                        f"({user.intentos_fallidos}/{cfg.max_intentos_fallidos}) desde IP {ip}.",
                        usuario=user,
                    )
                user.save(update_fields=["intentos_fallidos", "bloqueado_hasta"])
            log.warning("login fallido para '%s' desde %s", username[:100], ip)   # nunca la contraseña
            registrar_auditoria("Autenticación", "Intento de ingreso fallido",
                                f"Credenciales inválidas para usuario '{username[:100]}'",
                                request=request, usuario=user,
                                usuario_nombre=user.username if user else username[:100])
            return _render_login(request, cfg, {"error": MSG_GENERICO, "username_prev": username})
        if not user.is_active:                                             # A2 (paso 5)
            registrar_auditoria("Autenticación", "Ingreso denegado (cuenta inactiva)",
                                f"Cuenta '{user.username}' desactivada",
                                request=request, usuario=user, usuario_nombre=user.username)
            return _render_login(request, cfg, {"error": "Cuenta desactivada. Contacta a tu Supervisor o Administrador."})
        user.intentos_fallidos, user.bloqueado_hasta, user.ultimo_acceso = 0, None, timezone.now()
        user.save(update_fields=["intentos_fallidos", "bloqueado_hasta", "ultimo_acceso"])
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")   # paso 6
        log.info("login correcto: %s (%s) desde %s", user.username, user.rol_nombre, ip)
        registrar_auditoria("Autenticación", "Inicio de sesión",
                            f"Acceso exitoso como {user.rol_nombre}",
                            request=request, usuario=user)
        if user.cambio_obligatorio:                                        # A3 -> CU02
            return redirect("cambiar_password")
        return redirect("home")                                            # paso 7: según rol
    return _render_login(request, cfg)


@require_http_methods(["GET", "POST"])
def recuperar(request):
    """CU16 – Recuperación de contraseña autogestionada vía correo electrónico.
    Respuesta siempre idéntica (anti-enumeración) y enlace firmado de un solo uso (30 min)."""
    ctx = {}
    if request.method == "POST":
        email = request.POST.get("email", "").strip().lower()[:254]
        clave = f"recuperar-{_ip(request)}"
        cache.add(clave, 0, 3600)
        if cache.incr(clave) <= 5 and email and "@" in email:              # máx. 5 envíos por hora y origen
            u = Usuario.objects.filter(email__iexact=email, is_active=True).first()
            if u:
                uidb64 = urlsafe_base64_encode(force_bytes(u.pk))
                token = default_token_generator.make_token(u)
                enlace = request.build_absolute_uri(
                    reverse("recuperar_confirmar", kwargs={"uidb64": uidb64, "token": token})
                )
                cuerpo = (
                    f"Hola {u.nombre_completo or u.username},\n\n"
                    "Recibimos una solicitud para restablecer la contraseña de tu cuenta en el "
                    "Sistema SCADA de Trazabilidad Aceros AZA (Planta Renca).\n\n"
                    f"Ingresa al siguiente enlace de un solo uso (válido por 30 minutos):\n{enlace}\n\n"
                    "Si no solicitaste este cambio, puedes ignorar este correo de forma segura.\n"
                )
                try:
                    send_mail(
                        subject="Recuperación de contraseña · Sistema SCADA Aceros AZA",
                        message=cuerpo,
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        recipient_list=[u.email],
                        fail_silently=False,
                    )
                    log.info("enlace de recuperación enviado por correo para %s", u.username)
                    registrar_auditoria(
                        "Autenticación",
                        "Envío de recuperación por correo",
                        f"Se envió enlace temporal de recuperación al correo registrado de '{u.username}'",
                        request=request,
                        usuario=u,
                    )
                except Exception as exc:
                    log.error("error enviando correo de recuperación para %s: %s", u.username, exc)
        ctx["enviado"] = MSG_RECUPERACION
    return render(request, "recuperar.html", ctx)


@require_http_methods(["GET", "POST"])
def recuperar_confirmar(request, uidb64, token):
    """Confirma el enlace firmado enviado por correo y aplica política de complejidad."""
    user = None
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        cand = Usuario.objects.filter(pk=uid, is_active=True).first()
        if cand and default_token_generator.check_token(cand, token):
            user = cand
    except (TypeError, ValueError, OverflowError):
        user = None

    if not user:
        return render(request, "recuperar_confirmar.html", {"enlace_invalido": True}, status=400)

    ctx = {"cuenta": user}
    if request.method == "POST":
        nueva = request.POST.get("nueva", "")
        conf = request.POST.get("confirmacion", "")
        if nueva != conf:
            ctx["error"] = "La confirmación no coincide con la nueva contraseña."
        else:
            fallos = validar_politica(nueva)
            if fallos:
                ctx["fallos"] = fallos
            else:
                user.set_password(nueva)
                user.cambio_obligatorio = False
                user.intentos_fallidos = 0
                user.bloqueado_hasta = None
                user.save(update_fields=["password", "cambio_obligatorio", "intentos_fallidos", "bloqueado_hasta"])
                log.info("contraseña restablecida vía correo por %s desde %s", user.username, _ip(request))
                registrar_auditoria(
                    "Autenticación",
                    "Contraseña restablecida por correo",
                    f"Cuenta '{user.username}' completó recuperación vía enlace de correo",
                    request=request,
                    usuario=user,
                )
                messages.success(request, "Contraseña restablecida correctamente. Ya puedes iniciar sesión.")
                return redirect("login")
    return render(request, "recuperar_confirmar.html", ctx)


@require_http_methods(["POST", "GET"])
def logout_view(request):
    if request.user.is_authenticated:
        registrar_auditoria("Autenticación", "Cierre de sesión", "Salida del sistema", request=request, usuario=request.user)
    logout(request)
    return redirect("login")


@login_required
@require_http_methods(["GET", "POST"])
def cambiar_password(request):
    """CU02 – Cambiar contraseña inicial."""
    ctx = {}
    if request.method == "POST":
        temporal, nueva, conf = (request.POST.get(k, "") for k in ("temporal", "nueva", "confirmacion"))
        u = request.user
        if not u.check_password(temporal):                                 # A3
            ctx["error"] = "La contraseña temporal es incorrecta."
        elif nueva != conf:                                                # A2
            ctx["error"] = "La confirmación no coincide con la nueva contraseña."
        else:
            fallos = validar_politica(nueva, temporal)
            if fallos:                                                     # A1
                ctx["fallos"] = fallos
            else:
                u.set_password(nueva)
                u.cambio_obligatorio = False
                u.save(update_fields=["password", "cambio_obligatorio"])
                update_session_auth_hash(request, u)
                registrar_auditoria("Autenticación", "Cambio de contraseña",
                                    "Actualización obligatoria de contraseña inicial completada",
                                    request=request, usuario=u)
                messages.success(request, "Contraseña actualizada.")
                return redirect("home")
    return render(request, "cambiar_password.html", ctx)
