import csv
import io
import json
import logging
import random
import secrets
import statistics
import time
from datetime import timedelta
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models import Avg, Count, Max, Min, ProtectedError, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_GET, require_POST

from cuentas.decorators import rol_requerido
from cuentas.models import ConfiguracionSeguridad, Rol, Usuario
from .auditoria import registrar_auditoria
from .forms import ConfigSeguridadForm, LoteForm, ObservacionForm, RecetaForm, TokenForm, UsuarioForm
from .models import Alarma, EstadoInspeccion, Lote, Observacion, Receta, RegistroAuditoria, RegistroInspeccion, TokenApi, Turno
from .services import registrar_desde_payload

log = logging.getLogger("aza.seguridad")

OP, SUP, ADM = Rol.OPERADOR, Rol.SUPERVISOR, Rol.ADMINISTRADOR


def _estados():
    return [(e.nombre, e.nombre) for e in EstadoInspeccion.objects.exclude(nombre=RegistroInspeccion.SIN_RECETA).order_by("id")]


def _filtrar(request, qs, defecto_dias=None):
    """Filtros combinables (fechas, lote, receta, estado, turno, operador). Devuelve (qs, error, valores)."""
    g = request.GET
    desde, hasta = parse_date(g.get("desde", "") or ""), parse_date(g.get("hasta", "") or "")
    if not g and defecto_dias:
        desde = (timezone.localdate() - timedelta(days=defecto_dias))
    if desde and hasta and desde > hasta:                                   # A2: rango inválido -> no consulta
        return qs.none(), "El rango de fechas es inválido (la fecha inicial es posterior a la final).", g
    if desde:
        qs = qs.filter(fecha__date__gte=desde)
    if hasta:
        qs = qs.filter(fecha__date__lte=hasta)
    if g.get("lote"):
        qs = qs.filter(lote__codigo__icontains=g["lote"])
    if g.get("receta", "").isdigit():
        qs = qs.filter(receta_id=int(g["receta"]))
    if g.get("estado") in dict(_estados()):
        qs = qs.filter(estado__nombre=g["estado"])
    if g.get("turno", "").isdigit():
        qs = qs.filter(turno_id=int(g["turno"]))
    if g.get("operador", "").isdigit():
        qs = qs.filter(operador_id=int(g["operador"]))
    if g.get("con_obs") == "1":
        qs = qs.filter(observaciones__isnull=False).distinct()
    return qs, None, {"desde": desde or "", "hasta": hasta or "", "lote": g.get("lote", ""),
                      "receta": g.get("receta", ""), "estado": g.get("estado", ""),
                      "turno": g.get("turno", ""), "operador": g.get("operador", ""),
                      "con_obs": g.get("con_obs", "")}


def _kpis_operador():
    hoy = timezone.localdate()
    stats = RegistroInspeccion.objects.filter(fecha__date=hoy).aggregate(
        total=Count("id"),
        ap=Count("id", filter=Q(estado__nombre=RegistroInspeccion.APROBADO)),
        re=Count("id", filter=Q(estado__nombre=RegistroInspeccion.RECHAZADO)),
    )
    total, ap, re = stats["total"] or 0, stats["ap"] or 0, stats["re"] or 0
    return {
        "hoy_total": total,
        "hoy_ap": ap,
        "hoy_re": re,
        "hoy_tasa": round(ap * 100 / total, 1) if total else 0,
        "lotes_abiertos": Lote.objects.filter(fecha_fin__isnull=True).count(),
        "criticas_activas": Alarma.de_proceso().filter(nivel=Alarma.CRITICA, atendida=False).count(),
    }


def _rendimiento_turnos(qs):
    """Devuelve estadísticas comparativas garantizando los 3 turnos de planta."""
    agg = {
        row["turno_id"]: row
        for row in qs.values("turno_id").annotate(
            total=Count("id"),
            aprobados=Count("id", filter=Q(estado__nombre=RegistroInspeccion.APROBADO)),
            rechazados=Count("id", filter=Q(estado__nombre=RegistroInspeccion.RECHAZADO)),
            prom=Avg("angulo"),
        )
    }
    resultado = []
    for t in Turno.objects.order_by("id"):
        d = agg.get(t.pk, {})
        tot = d.get("total", 0)
        ap = d.get("aprobados", 0)
        re = d.get("rechazados", 0)
        prom = d.get("prom")
        resultado.append({
            "nombre": t.nombre,
            "horario": f"{t.hora_inicio:%H:%M}–{t.hora_fin:%H:%M}",
            "total": tot,
            "aprobados": ap,
            "rechazados": re,
            "tasa": round(ap * 100 / tot, 1) if tot else 0,
            "prom": round(prom, 2) if prom is not None else None,
        })
    return resultado


def _rendimiento_operadores(qs):
    """Estadísticas de productividad y calidad por operador (incluye lotes iniciados/terminados)."""
    agg = {
        row["operador_id"]: row
        for row in qs.filter(operador__isnull=False).values("operador_id").annotate(
            total=Count("id"),
            aprobados=Count("id", filter=Q(estado__nombre=RegistroInspeccion.APROBADO)),
            rechazados=Count("id", filter=Q(estado__nombre=RegistroInspeccion.RECHAZADO)),
            prom=Avg("angulo"),
        )
    }
    iniciados = dict(Lote.objects.filter(operador_inicio__isnull=False).values_list("operador_inicio_id").annotate(n=Count("id")))
    finalizados = dict(Lote.objects.filter(operador_fin__isnull=False).values_list("operador_fin_id").annotate(n=Count("id")))
    operadores = Usuario.objects.filter(rol__nombre=OP).order_by("username")
    filas = []
    for u in operadores:
        d = agg.get(u.pk, {})
        tot = d.get("total", 0)
        ap = d.get("aprobados", 0)
        re = d.get("rechazados", 0)
        prom = d.get("prom")
        ini = iniciados.get(u.pk, 0)
        fin = finalizados.get(u.pk, 0)
        if tot or ini or fin or u.is_active:
            filas.append({
                "id": u.pk,
                "username": u.username,
                "nombre": u.nombre_completo or u.username,
                "activo": u.is_active,
                "total": tot,
                "aprobados": ap,
                "rechazados": re,
                "tasa": round(ap * 100 / tot, 1) if tot else 0,
                "prom": round(prom, 2) if prom is not None else None,
                "iniciados": ini,
                "finalizados": fin,
            })
    filas.sort(key=lambda x: (-x["total"], x["username"]))
    return filas


def _chart_eficiencia_operadores(rend_ops):
    """Prepara series JSON para el gráfico comparativo de eficiencia de usuarios (Chart.js)."""
    return {
        "labels": [op["nombre"] for op in rend_ops],
        "usernames": [op["username"] for op in rend_ops],
        "tasa": [op["tasa"] for op in rend_ops],
        "aprobados": [op["aprobados"] for op in rend_ops],
        "rechazados": [op["rechazados"] for op in rend_ops],
        "total": [op["total"] for op in rend_ops],
        "con_datos": any(op["total"] > 0 for op in rend_ops),
    }


def _estadistica_proceso(qs):
    """Calcula media (μ), desviación estándar muestral (σ) e índices de capacidad Cp / Cpk."""
    rows = list(qs.values_list("angulo", "limite_min", "limite_max"))
    n = len(rows)
    if n == 0:
        return {
            "n": 0, "prom": None, "sigma": None, "cp": None, "cpk": None,
            "estado": "Sin lecturas en el rango", "clase": "info", "banda": None,
        }
    angulos = [r[0] for r in rows]
    prom = sum(angulos) / n
    sigma = statistics.stdev(angulos) if n >= 2 else None
    ventanas = {(lo, hi) for _, lo, hi in rows if lo is not None and hi is not None}

    cp = cpk = None
    banda = None
    if len(ventanas) > 1:
        estado, clase = "Filtra por 1 receta para Cp / Cpk", "info"
    elif n < 2:
        estado, clase = "Requiere ≥ 2 lecturas para σ / Cpk", "info"
    elif not ventanas:
        estado, clase = "Sin límites de tolerancia", "info"
    elif sigma == 0:
        lo, hi = next(iter(ventanas))
        banda = f"{lo}°–{hi}°"
        estado = "Sin variación (σ = 0)" if lo <= prom <= hi else "Centrado fuera de banda (σ = 0)"
        clase = "ok" if lo <= prom <= hi else "bad"
    else:
        lo, hi = next(iter(ventanas))
        banda = f"{lo}°–{hi}°"
        cp = round((hi - lo) / (6.0 * sigma), 2)
        cpk = round(min(hi - prom, prom - lo) / (3.0 * sigma), 2)
        if cpk >= 1.33:
            estado, clase = "Proceso capaz (Cpk ≥ 1,33)", "ok"
        elif cpk >= 1.0:
            estado, clase = "Capacidad marginal (1,00 – 1,32)", "warn"
        else:
            estado, clase = "Fuera de capacidad (Cpk < 1,00)", "bad"

    return {
        "n": n,
        "prom": round(prom, 2),
        "sigma": round(sigma, 3) if sigma is not None else None,
        "cp": cp,
        "cpk": cpk,
        "estado": estado,
        "clase": clase,
        "banda": banda,
    }


@require_GET
def health_check(request):
    """Endpoint de salud y latencia de BD para monitoreo en producción (Render/ES4)."""
    t0 = time.perf_counter()
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        lat_ms = round((time.perf_counter() - t0) * 1000, 2)
        engine = "postgresql" if "postgresql" in connection.settings_dict.get("ENGINE", "") else "sqlite"
        return JsonResponse({
            "status": "ok",
            "database": "ok",
            "engine": engine,
            "db_latency_ms": lat_ms,
            "timestamp": timezone.localtime().isoformat(),
        })
    except Exception:
        return JsonResponse({"status": "degraded", "database": "error"}, status=503)


# ---------------------------------------------------------------- Operador
@rol_requerido(OP)
def op_inspeccion(request):                                              # CU03
    ultima = RegistroInspeccion.objects.select_related(
        "lote", "lote__operador_inicio", "lote__operador_activo", "lote__operador_fin", "receta", "estado", "turno", "operador"
    ).first()
    lotes_activos = Lote.objects.filter(fecha_fin__isnull=True).select_related(
        "receta", "operador_inicio", "operador_activo"
    ).order_by("-fecha_inicio")
    ctx = {
        "ultima": ultima,
        "ultima_conf": (ultima.metricas or {}).get("angle_confidence", "ESTÁNDAR") if ultima else "EN ESPERA",
        "alarmas": Alarma.de_proceso()[:5],
        "lotes_activos": lotes_activos,
        **_kpis_operador(),
    }
    return render(request, "operador/inspeccion.html", ctx)


@rol_requerido(OP)
@require_POST
def op_lote_accion(request, pk):
    """Permite al operador iniciar/relevar o finalizar un disco/lote en planta."""
    l = get_object_or_404(Lote, pk=pk)
    accion = request.POST.get("accion")
    if not l.abierto:
        messages.error(request, f"El lote {l.codigo} ya fue finalizado.")
        return redirect("op_inspeccion")
    if accion == "iniciar":
        era_nuevo = l.operador_inicio_id is None
        if era_nuevo:
            l.operador_inicio = request.user
        l.operador_activo = request.user
        l.save(update_fields=["operador_inicio", "operador_activo"])
        verbo = "inició el lote" if era_nuevo else "asumió el turno del lote"
        registrar_auditoria("Operación en Línea", "Inicio / Relevo de lote",
                            f"{request.user.username} {verbo} {l.codigo}", request=request)
        messages.success(request, f"Has asumido la operación en línea del lote {l.codigo}.")
    elif accion == "terminar":
        if l.operador_inicio_id is None:
            l.operador_inicio = request.user
        l.operador_fin = request.user
        l.operador_activo = None
        l.fecha_fin = timezone.now()
        l.save(update_fields=["operador_inicio", "operador_fin", "operador_activo", "fecha_fin"])
        registrar_auditoria("Operación en Línea", "Término de lote / disco",
                            f"{request.user.username} finalizó el lote {l.codigo}", request=request)
        messages.success(request, f"Lote {l.codigo} finalizado y cerrado por {request.user.nombre_completo}.")
    return redirect("op_inspeccion")


@rol_requerido(OP)
def op_ultima_json(request):                                             # actualización sin recargar
    r = RegistroInspeccion.objects.select_related(
        "lote", "lote__operador_inicio", "lote__operador_activo", "receta", "estado", "turno", "operador"
    ).first()
    m = (r.metricas or {}) if r else {}
    return JsonResponse({
        "ultima": r and {
            "id": r.pk, "codigo": r.codigo, "estado": r.estado.nombre, "angulo": r.angulo,
            "lote": r.lote.codigo, "batch": r.id_batch, "receta": r.receta.nombre if r.receta else "Sin receta",
            "material": f"{r.receta.material} · Ø{r.receta.espesor_mm} mm" if r.receta else "Sin especificación",
            "rendimiento_km": r.receta.rendimiento_km if r.receta else None,
            "angulo_ideal": r.receta.ideal_calculado if r.receta else None,
            "turno": r.turno.nombre if r.turno else "—",
            "operador": (r.operador.nombre_completo if r.operador else (r.lote.operador_activo.nombre_completo if r.lote.operador_activo else "—")),
            "op_inicio": r.lote.operador_inicio.nombre_completo if r.lote.operador_inicio else "Pendiente",
            "confianza": m.get("angle_confidence", "ESTÁNDAR"),
            "escena": m.get("scene", "oscura"),
            "frames": m.get("total_frames", 200),
            "radio": m.get("circle_radius"),
            "carpeta": r.carpeta,
            "min": r.limite_min, "max": r.limite_max,
            "guia": r.guia_operativa(),
            "hora": timezone.localtime(r.fecha).strftime("%d/%m %H:%M:%S"),
        },
        "kpis": _kpis_operador(),
        "alarmas": [{"nivel": a.nivel, "tipo": a.tipo, "texto": a.descripcion,
                     "hora": timezone.localtime(a.fecha).strftime("%d/%m %H:%M:%S")} for a in Alarma.de_proceso()[:5]]})


@rol_requerido(OP)
def op_historial(request):                                               # CU04
    qs, error, f = _filtrar(request, RegistroInspeccion.objects.select_related("lote", "receta", "estado", "turno", "operador"))
    page = Paginator(qs, 20).get_page(request.GET.get("page"))
    return render(request, "operador/historial.html", {
        "page": page, "error": error, "f": f, "recetas": Receta.objects.all(), "estados": _estados(),
        "turnos": Turno.objects.order_by("id"), "operadores": Usuario.objects.filter(rol__nombre=OP).order_by("username")})


@rol_requerido(OP)
def op_alarmas(request):                                                 # CU05
    nivel = request.GET.get("nivel")
    base_qs = Alarma.de_proceso().select_related("lote", "registro")
    counts = {
        "todas": base_qs.count(),
        "critica": base_qs.filter(nivel=Alarma.CRITICA).count(),
        "informativa": base_qs.filter(nivel=Alarma.INFORMATIVA).count(),
    }
    qs = base_qs.filter(nivel=nivel) if nivel in (Alarma.CRITICA, Alarma.INFORMATIVA) else base_qs
    return render(request, "operador/alarmas.html", {"alarmas": qs[:100], "nivel": nivel, "counts": counts})


@rol_requerido(OP)
@require_POST
def op_alarma_atender(request, pk):
    a = get_object_or_404(Alarma.de_proceso(), pk=pk)
    if not a.atendida:
        a.atendida = True
        a.save(update_fields=["atendida"])
        registrar_auditoria("Alarmas", "Reconocimiento de alarma", f"Marcó como atendida la alarma #{a.pk} ({a.tipo})", request=request)
        messages.success(request, "Alarma marcada como atendida.")
    nivel = request.POST.get("nivel")
    if nivel in (Alarma.CRITICA, Alarma.INFORMATIVA):
        return redirect(f"{reverse('op_alarmas')}?nivel={nivel}")
    return redirect("op_alarmas")


@rol_requerido(OP, SUP, ADM)
def detalle(request, pk):                                                # detalle + CU14 + revisión Admin
    reg = get_object_or_404(
        RegistroInspeccion.objects.select_related(
            "lote", "lote__operador_inicio", "lote__operador_fin",
            "receta", "estado", "estado_original", "turno", "operador", "revisado_por",
        ), pk=pk
    )
    form = ObservacionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        o = form.save(commit=False)
        o.registro, o.usuario = reg, request.user                        # autor y fecha automáticos
        o.save()
        registrar_auditoria("Inspecciones", "Observación técnica registrada",
                            f"{reg.codigo} [{o.get_tipo_display()}]: {o.descripcion[:100]}", request=request)
        messages.success(request, "Observación guardada.")
        return redirect("detalle", pk=pk)
    raw_m = reg.metricas or {}
    metricas = sorted(raw_m.items())
    desviacion = None
    if reg.limite_min is not None and reg.limite_max is not None:
        nominal = round((reg.limite_min + reg.limite_max) / 2, 2)
        desviacion = {"nominal": nominal, "delta": round(reg.angulo - nominal, 2),
                      "margen_inf": round(reg.angulo - reg.limite_min, 2),
                      "margen_sup": round(reg.limite_max - reg.angulo, 2)}
    resumen_m = {
        "confianza_angulo": raw_m.get("angle_confidence"),
        "confianza_salida": raw_m.get("exit_confidence"),
        "escena": raw_m.get("scene"),
        "metodo_circulo": raw_m.get("circle_method"),
        "radio_circulo": raw_m.get("circle_radius"),
        "frames": raw_m.get("total_frames"),
    }
    return render(request, "detalle.html", {
        "r": reg, "form": form, "metricas": metricas, "resumen_m": resumen_m, "desviacion": desviacion,
        "obs": reg.observaciones.select_related("usuario")})


@rol_requerido(ADM)
@require_POST
def adm_inspeccion_decision(request, pk):
    """Aprobación o rechazo administrativo auditado de una inspección con justificación obligatoria."""
    reg = get_object_or_404(RegistroInspeccion.objects.select_related("estado", "estado_original", "lote"), pk=pk)
    decision = request.POST.get("decision", "").strip()
    justificacion = request.POST.get("justificacion", "").strip()

    if decision not in (RegistroInspeccion.APROBADO, RegistroInspeccion.RECHAZADO):
        messages.error(request, "Selecciona una decisión válida (Aprobado o Rechazado).")
        return redirect("detalle", pk=pk)
    if len(justificacion) < 10 or len(justificacion) > 500:
        messages.error(request, "Ingresa una justificación técnica obligatoria (entre 10 y 500 caracteres).")
        return redirect("detalle", pk=pk)

    estado_ant = reg.estado.nombre
    nuevo_estado = EstadoInspeccion.objects.get_or_create(nombre=decision)[0]
    with transaction.atomic():
        if reg.estado_original_id is None:
            reg.estado_original = reg.estado
        reg.estado = nuevo_estado
        reg.revisado_por = request.user
        reg.fecha_revision = timezone.now()
        reg.justificacion_revision = justificacion
        reg.save(update_fields=[
            "estado_original", "estado", "revisado_por", "fecha_revision", "justificacion_revision"
        ])
        Observacion.objects.create(
            registro=reg,
            usuario=request.user,
            tipo="correccion",
            descripcion=f"[Decisión administrativa: {estado_ant} → {decision}] {justificacion}"[:500],
        )
        registrar_auditoria(
            "Inspecciones",
            f"Decisión administrativa ({decision})",
            f"{reg.codigo} (lote {reg.lote.codigo}): {estado_ant} → {decision} · Justificación: {justificacion}",
            request=request,
        )
    log.info("admin %s decidió %s en %s (antes %s)", request.user.username, decision, reg.codigo, estado_ant)
    messages.success(request, f"Decisión registrada y auditada: {reg.codigo} marcado como {decision}.")
    return redirect("detalle", pk=pk)


# ---------------------------------------------------------------- Supervisor
@rol_requerido(SUP)
def sup_dashboard(request):                                              # CU06
    qs, error, f = _filtrar(request, RegistroInspeccion.objects.all(), defecto_dias=7)
    total = qs.count()
    aprobados = qs.filter(estado__nombre=RegistroInspeccion.APROBADO).count()
    rechazados = qs.filter(estado__nombre=RegistroInspeccion.RECHAZADO).count()

    def agrupar(campo, vacio):
        filas = qs.values(campo).annotate(n=Count("id")).order_by(campo)
        return [(x[campo] or vacio, x["n"]) for x in filas]

    rend_ops = _rendimiento_operadores(qs)
    alertas_seg = list(Alarma.de_seguridad().filter(atendida=False).select_related("usuario", "usuario__rol")[:8])
    ops_bloqueados = Usuario.objects.filter(rol__nombre=OP, bloqueado_hasta__gt=timezone.now()).count()
    return render(request, "supervisor/dashboard.html", {
        "total": total, "aprobados": aprobados, "rechazados": rechazados, "error": error, "f": f,
        "tasa_ap": round(aprobados * 100 / total, 1) if total else 0,
        "tasa_re": round(rechazados * 100 / total, 1) if total else 0,
        "por_turno": agrupar("turno__nombre", "Sin turno"), "por_receta": agrupar("receta__nombre", "Sin receta"),
        # Consulta sobre el dato semiestructurado (metricas.json de cada ráfaga): confianza del ángulo
        "por_confianza": agrupar("metricas__angle_confidence", "Sin métricas"),
        "rendimiento_turnos": _rendimiento_turnos(qs),
        "rendimiento_operadores": rend_ops,
        "chart_operadores": _chart_eficiencia_operadores(rend_ops),
        "estadistica": _estadistica_proceso(qs),
        "alertas_seguridad": alertas_seg,
        "ops_bloqueados": ops_bloqueados,
        "recetas": Receta.objects.all(), "estados": _estados(),
        "turnos": Turno.objects.order_by("id"), "operadores": Usuario.objects.filter(rol__nombre=OP).order_by("username")})


@rol_requerido(SUP)
@require_GET
def sup_alertas_seguridad_json(request):
    """Notificaciones en tiempo real de bloqueos e intentos fallidos reiterados para el Supervisor."""
    alertas = list(Alarma.de_seguridad().filter(atendida=False).select_related("usuario", "usuario__rol")[:8])
    return JsonResponse({
        "count": len(alertas),
        "alertas": [
            {
                "id": a.pk,
                "nivel": a.nivel,
                "descripcion": a.descripcion,
                "hora": timezone.localtime(a.fecha).strftime("%d/%m %H:%M:%S"),
                "usuario_id": a.usuario_id if (a.usuario and a.usuario.rol_nombre == OP) else None,
                "usuario_nombre": a.usuario.username if a.usuario else None,
            }
            for a in alertas
        ],
    })


@rol_requerido(SUP)
def sup_operadores(request):
    """Panel de habilitación y desbloqueo ágil de operadores para el Supervisor de turno."""
    operadores = Usuario.objects.filter(rol__nombre=OP).order_by("username")
    alertas_seg = list(Alarma.de_seguridad().filter(atendida=False).select_related("usuario", "usuario__rol")[:20])
    return render(request, "supervisor/operadores.html", {
        "operadores": operadores,
        "alertas_seguridad": alertas_seg,
    })


@rol_requerido(SUP)
@require_POST
def sup_operador_habilitar(request, pk):
    """Permite al Supervisor desbloquear/habilitar en 1 clic solo cuentas con rol Operador."""
    u = get_object_or_404(Usuario.objects.select_related("rol"), pk=pk)
    if u.rol_nombre != OP:
        registrar_auditoria(
            "Supervisión",
            "Intento bloqueado de habilitar cuenta no operador",
            f"Supervisor intentó habilitar a '{u.username}' (rol {u.rol_nombre})",
            request=request,
        )
        return HttpResponse("Acceso denegado: solo puedes habilitar cuentas de Operador.", status=403)
    u.is_active = True
    u.intentos_fallidos = 0
    u.bloqueado_hasta = None
    u.save(update_fields=["is_active", "intentos_fallidos", "bloqueado_hasta"])
    Alarma.de_seguridad().filter(usuario=u, atendida=False).update(atendida=True)
    log.info("supervisor %s habilitó/desbloqueó al operador %s", request.user.username, u.username)
    registrar_auditoria(
        "Supervisión",
        "Habilitación rápida de operador",
        f"Desbloqueó y habilitó la cuenta de operador '{u.username}' ({u.nombre_completo})",
        request=request,
    )
    messages.success(request, f"Operador '{u.username}' desbloqueado y habilitado para operar.")
    destino = request.POST.get("next")
    return redirect(destino if destino in ("sup_dashboard", "sup_operadores") else "sup_operadores")


@rol_requerido(SUP)
@require_POST
def sup_alerta_seguridad_atender(request, pk):
    a = get_object_or_404(Alarma.de_seguridad(), pk=pk)
    if not a.atendida:
        a.atendida = True
        a.save(update_fields=["atendida"])
        registrar_auditoria(
            "Supervisión",
            "Alerta de seguridad revisada",
            f"Marcó revisada la alerta de seguridad #{a.pk}",
            request=request,
        )
        messages.success(request, "Alerta de seguridad marcada como revisada.")
    destino = request.POST.get("next")
    return redirect(destino if destino in ("sup_dashboard", "sup_operadores") else "sup_dashboard")


@rol_requerido(SUP)
def sup_tendencias(request):                                             # CU07
    qs, error, f = _filtrar(request, RegistroInspeccion.objects.select_related("estado"), defecto_dias=7)
    pts = list(qs.order_by("-fecha")[:500])[::-1]                        # A3: máx. 500 puntos
    angulos = [p.angulo for p in pts]
    stats_tend = {
        "n": len(pts),
        "min": round(min(angulos), 2) if angulos else None,
        "prom": round(sum(angulos) / len(angulos), 2) if angulos else None,
        "max": round(max(angulos), 2) if angulos else None,
        "rechazos": sum(1 for p in pts if p.estado.nombre == RegistroInspeccion.RECHAZADO),
    }
    data = {"labels": [timezone.localtime(p.fecha).strftime("%d/%m %H:%M") for p in pts],
            "angulo": angulos, "min": [p.limite_min for p in pts],
            "max": [p.limite_max for p in pts], "estado": [p.estado.nombre for p in pts],
            "batches": [p.id_batch for p in pts], "ids": [p.pk for p in pts]}
    return render(request, "supervisor/tendencias.html", {
        "data": data, "stats_tend": stats_tend, "error": error, "f": f,
        "recetas": Receta.objects.all(), "estados": _estados(),
        "turnos": Turno.objects.order_by("id"), "operadores": Usuario.objects.filter(rol__nombre=OP).order_by("username")})


@rol_requerido(SUP)
def sup_lote(request):                                                   # CU08
    q = request.GET.get("q", "").strip()
    lote, insp, aviso, lote_stats = None, [], None, None
    if q:
        lote = Lote.objects.select_related("receta", "operador_inicio", "operador_activo", "operador_fin").filter(codigo=q).first()
        if not lote:
            aviso = "Lote no encontrado"                                 # A1
        else:
            insp = list(lote.inspecciones.select_related("estado", "turno", "operador").prefetch_related("observaciones", "alarmas"))
            total = len(insp)
            ap = sum(1 for x in insp if x.estado.nombre == RegistroInspeccion.APROBADO)
            re = sum(1 for x in insp if x.estado.nombre == RegistroInspeccion.RECHAZADO)
            lote_stats = {
                "total": total, "aprobados": ap, "rechazados": re,
                "tasa_ap": round(ap * 100 / total, 1) if total else 0,
                "avance": min(100, round(total * 100 / lote.cantidad, 1)) if lote.cantidad else None,
            }
    lotes_recientes = Lote.objects.select_related("receta").order_by("-fecha_inicio")[:8]
    return render(request, "supervisor/lote.html", {
        "q": q, "lote": lote, "insp": insp, "aviso": aviso, "lote_stats": lote_stats, "lotes_recientes": lotes_recientes})


def _celda(v):
    s = str(v)
    return "'" + s if s[:1] in "=+-@" else s                             # evita inyección de fórmulas en Excel


@rol_requerido(SUP, ADM)
def sup_informe_gestion(request):                                        # Informe ejecutivo de gestión (visualización + impresión/PDF)
    qs, error, f = _filtrar(
        request,
        RegistroInspeccion.objects.select_related("lote", "receta", "estado", "turno", "operador"),
        defecto_dias=7,
    )
    if error:
        messages.error(request, error)
    tot = qs.count()
    ap = qs.filter(estado__nombre=RegistroInspeccion.APROBADO).count()
    re_ = qs.filter(estado__nombre=RegistroInspeccion.RECHAZADO).count()
    tasa_ap = round(ap * 100 / tot, 1) if tot else 0
    tasa_re = round(re_ * 100 / tot, 1) if tot else 0
    ang = qs.aggregate(prom=Avg("angulo"), minimo=Min("angulo"), maximo=Max("angulo"))
    turnos = _rendimiento_turnos(qs)
    operadores = _rendimiento_operadores(qs)

    # Desglose de conformidad por receta
    rec_rows = (
        qs.values("receta__codigo_letra", "receta__nombre", "receta__min_tol", "receta__max_tol")
        .annotate(
            total=Count("id"),
            aprobados=Count("id", filter=Q(estado__nombre=RegistroInspeccion.APROBADO)),
            rechazados=Count("id", filter=Q(estado__nombre=RegistroInspeccion.RECHAZADO)),
            prom=Avg("angulo"),
        )
        .order_by("-total")
    )
    por_receta = []
    for r in rec_rows:
        rt = r["total"]
        por_receta.append({
            "letra": r["receta__codigo_letra"] or "—",
            "nombre": r["receta__nombre"] or "Sin receta",
            "min_tol": r["receta__min_tol"],
            "max_tol": r["receta__max_tol"],
            "total": rt,
            "aprobados": r["aprobados"],
            "rechazados": r["rechazados"],
            "prom": round(r["prom"], 2) if r["prom"] is not None else None,
            "tasa": round(r["aprobados"] * 100 / rt, 1) if rt else 0,
        })

    # Lotes involucrados en el período
    lote_ids = list(qs.values_list("lote_id", flat=True).distinct())
    lotes_periodo = (
        Lote.objects.filter(pk__in=lote_ids)
        .select_related("receta", "operador_inicio", "operador_activo", "operador_fin")
        .annotate(
            n_insp=Count("inspecciones", filter=Q(inspecciones__in=qs)),
            n_rech=Count("inspecciones", filter=Q(inspecciones__in=qs, inspecciones__estado__nombre=RegistroInspeccion.RECHAZADO)),
        )
        .order_by("-fecha_inicio")
    )

    alarmas_qs = Alarma.de_proceso().filter(nivel=Alarma.CRITICA).select_related("lote", "registro", "registro__operador")
    if f["desde"]:
        alarmas_qs = alarmas_qs.filter(fecha__date__gte=f["desde"])
    if f["hasta"]:
        alarmas_qs = alarmas_qs.filter(fecha__date__lte=f["hasta"])
    if f["lote"]:
        alarmas_qs = alarmas_qs.filter(lote__codigo__icontains=f["lote"])
    alarmas_criticas_total = alarmas_qs.count()
    alarmas_criticas = list(alarmas_qs[:10])

    # Conclusión ejecutiva automática basada en los indicadores del período
    turnos_con_datos = [t for t in turnos if t["total"] > 0]
    mejor_turno = max(turnos_con_datos, key=lambda t: t["tasa"]) if turnos_con_datos else None
    peor_turno = min(turnos_con_datos, key=lambda t: t["tasa"]) if turnos_con_datos else None

    registrar_auditoria(
        "Supervisión",
        "Generación de informe de gestión",
        f"Emitió informe ejecutivo en pantalla ({tot} inspecciones, conformidad {tasa_ap}%)",
        request=request,
    )

    return render(request, "supervisor/informe.html", {
        "emitido_en": timezone.localtime(),
        "total": tot,
        "aprobados": ap,
        "rechazados": re_,
        "tasa_ap": tasa_ap,
        "tasa_re": tasa_re,
        "ang_prom": round(ang["prom"], 2) if ang["prom"] is not None else None,
        "ang_min": round(ang["minimo"], 2) if ang["minimo"] is not None else None,
        "ang_max": round(ang["maximo"], 2) if ang["maximo"] is not None else None,
        "rendimiento_turnos": turnos,
        "rendimiento_operadores": operadores,
        "chart_operadores": _chart_eficiencia_operadores(operadores),
        "estadistica": _estadistica_proceso(qs),
        "por_receta": por_receta,
        "lotes_periodo": lotes_periodo,
        "alarmas_criticas_total": alarmas_criticas_total,
        "alarmas_criticas": alarmas_criticas,
        "mejor_turno": mejor_turno,
        "peor_turno": peor_turno,
        "f": f,
        "recetas": Receta.objects.all(),
        "estados": _estados(),
        "turnos": Turno.objects.all(),
        "operadores": Usuario.objects.filter(rol__nombre=OP).order_by("username"),
    })


@rol_requerido(SUP)
def sup_exportar(request):                                               # CU09
    qs, error, _ = _filtrar(request, RegistroInspeccion.objects.select_related("lote", "receta", "estado", "turno", "operador"))
    if error or not qs.exists():                                         # A1
        messages.warning(request, error or "No hay registros para exportar con esos filtros.")
        return redirect("sup_dashboard")
    registrar_auditoria("Supervisión", "Exportación de reporte CSV",
                        f"Descarga de {qs.count()} registros de inspección", request=request)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="reporte_inspecciones.csv"'
    resp.write("\ufeff")
    w = csv.writer(resp)
    w.writerow(["inspeccion", "fecha", "turno", "operador", "lote", "batch", "receta", "angulo", "limite_min", "limite_max", "estado"])
    for r in qs.iterator():
        w.writerow([r.codigo, timezone.localtime(r.fecha).strftime("%Y-%m-%d %H:%M:%S"),
                    r.turno.nombre if r.turno else "",
                    _celda(r.operador.username if r.operador else ""),
                    _celda(r.lote.codigo),
                    _celda(r.id_batch), _celda(r.receta.nombre if r.receta else ""), r.angulo,
                    r.limite_min if r.limite_min is not None else "", r.limite_max if r.limite_max is not None else "", r.estado.nombre])
    return resp


# ---------------------------------------------------------------- Administrador
def _resumen_admin():
    hoy = timezone.localdate()
    hace_7d = hoy - timedelta(days=7)
    qs_hoy = RegistroInspeccion.objects.filter(fecha__date=hoy)
    qs_7d = RegistroInspeccion.objects.filter(fecha__date__gte=hace_7d)
    tot_hoy, ap_hoy = qs_hoy.count(), qs_hoy.filter(estado__nombre=RegistroInspeccion.APROBADO).count()
    tot_7d, ap_7d = qs_7d.count(), qs_7d.filter(estado__nombre=RegistroInspeccion.APROBADO).count()
    cfg = ConfiguracionSeguridad.actual()
    return {
        "insp_hoy": tot_hoy,
        "tasa_hoy": round(ap_hoy * 100 / tot_hoy, 1) if tot_hoy else 0,
        "insp_7d": tot_7d,
        "tasa_7d": round(ap_7d * 100 / tot_7d, 1) if tot_7d else 0,
        "lotes_abiertos": Lote.objects.filter(fecha_fin__isnull=True).count(),
        "recetas_activas": Receta.objects.filter(activo=True).count(),
        "tokens_activos": TokenApi.objects.filter(activo=True).count(),
        "alarmas_criticas": Alarma.de_proceso().filter(nivel=Alarma.CRITICA, fecha__date__gte=hace_7d).count(),
        "cuentas_bloqueadas": sum(1 for u in Usuario.objects.filter(bloqueado_hasta__gt=timezone.now())),
        "max_intentos_fallidos": cfg.max_intentos_fallidos,
        "minutos_bloqueo": cfg.minutos_bloqueo,
        "acciones_hoy": RegistroAuditoria.objects.filter(fecha__date=hoy).count(),
    }


@rol_requerido(ADM)
def adm_panel(request):
    """Panel ejecutivo del Administrador: data crítica de planta, seguridad y bitácora completa de auditoría."""
    audit_qs = RegistroAuditoria.objects.select_related("usuario").all()
    g = request.GET
    f_usuario = g.get("usuario", "").strip()
    f_modulo = g.get("modulo", "").strip()
    f_desde = parse_date(g.get("desde", "") or "")
    f_hasta = parse_date(g.get("hasta", "") or "")
    if f_usuario:
        audit_qs = audit_qs.filter(usuario_nombre__icontains=f_usuario)
    if f_modulo:
        audit_qs = audit_qs.filter(modulo=f_modulo)
    if f_desde:
        audit_qs = audit_qs.filter(fecha__date__gte=f_desde)
    if f_hasta:
        audit_qs = audit_qs.filter(fecha__date__lte=f_hasta)

    page = Paginator(audit_qs, 35).get_page(g.get("page"))
    modulos = list(RegistroAuditoria.objects.values_list("modulo", flat=True).distinct().order_by("modulo"))
    qs_7d = RegistroInspeccion.objects.filter(fecha__date__gte=timezone.localdate() - timedelta(days=7))
    lotes_en_curso = Lote.objects.filter(fecha_fin__isnull=True).select_related(
        "receta", "operador_inicio", "operador_activo"
    ).annotate(n_insp=Count("inspecciones")).order_by("-fecha_inicio")
    rend_ops = _rendimiento_operadores(qs_7d)

    inspecciones_recientes = RegistroInspeccion.objects.select_related(
        "lote", "receta", "estado", "operador", "revisado_por"
    )[:10]

    return render(request, "admin/panel.html", {
        "resumen": _resumen_admin(),
        "lotes_en_curso": lotes_en_curso,
        "inspecciones_recientes": inspecciones_recientes,
        "rendimiento_turnos": _rendimiento_turnos(qs_7d),
        "rendimiento_operadores": rend_ops[:6],
        "chart_operadores": _chart_eficiencia_operadores(rend_ops),
        "alarmas_recientes": Alarma.de_proceso().select_related("lote", "registro", "usuario")[:8],
        "page": page,
        "modulos": modulos,
        "f": {"usuario": f_usuario, "modulo": f_modulo, "desde": f_desde or "", "hasta": f_hasta or ""},
    })


@rol_requerido(ADM)
def adm_usuarios(request):                                               # CU10
    cfg = ConfiguracionSeguridad.actual()
    accion = request.POST.get("accion") if request.method == "POST" else None
    form = UsuarioForm(request.POST if accion == "crear" else None)
    seg_form = ConfigSeguridadForm(request.POST if accion == "seguridad" else None, instance=cfg)
    temporal = None

    if request.method == "POST" and accion == "crear" and form.is_valid():
        temporal = "Tmp" + secrets.token_urlsafe(8) + "9a"
        u = Usuario(
            username=form.cleaned_data["username"],
            nombre_completo=form.cleaned_data["nombre_completo"],
            email=form.cleaned_data["email"],
            rol=form.cleaned_data["rol"],
            cambio_obligatorio=True,
        )
        u.set_password(temporal)
        u.save()
        log.info("admin %s creó el usuario %s (rol %s)", request.user.username, u.username, u.rol_nombre)
        registrar_auditoria(
            "Usuarios",
            "Creación de usuario",
            f"Creó cuenta '{u.username}' ({u.nombre_completo}, {u.email}) con rol {u.rol_nombre}",
            request=request,
        )
        form = UsuarioForm()                                             # contraseña temporal se muestra una sola vez
    elif request.method == "POST" and accion == "seguridad" and seg_form.is_valid():
        antes_int, antes_min = cfg.max_intentos_fallidos, cfg.minutos_bloqueo
        cfg = seg_form.save(commit=False)
        cfg.actualizado_por = request.user
        cfg.save()
        log.info(
            "admin %s actualizó política de bloqueo: %s intentos / %s min",
            request.user.username, cfg.max_intentos_fallidos, cfg.minutos_bloqueo,
        )
        registrar_auditoria(
            "Seguridad",
            "Política de bloqueo actualizada",
            (
                f"Intentos fallidos: {antes_int} → {cfg.max_intentos_fallidos} · "
                f"Bloqueo: {antes_min} → {cfg.minutos_bloqueo} min · "
                f"Rate Limit login: {cfg.login_rate_limit}/min · "
                f"CAPTCHA: {'ON' if cfg.captcha_activo else 'OFF'}"
            ),
            request=request,
        )
        messages.success(
            request,
            f"Política de seguridad actualizada: máximo {cfg.max_intentos_fallidos} intentos fallidos "
            f"({cfg.minutos_bloqueo} min de bloqueo · RL {cfg.login_rate_limit}/min · CAPTCHA {'activo' if cfg.captcha_activo else 'desactivado'}).",
        )
        return redirect("adm_usuarios")

    return render(request, "admin/usuarios.html", {
        "form": form,
        "seg_form": seg_form,
        "cfg_seguridad": cfg,
        "temporal": temporal,
        "usuarios": Usuario.objects.select_related("rol").order_by("username"),
        "roles": Rol.objects.all(),
        "resumen": _resumen_admin(),
    })


@rol_requerido(ADM)
@require_POST
def adm_usuario_accion(request, pk):
    u = get_object_or_404(Usuario, pk=pk)
    accion = request.POST.get("accion")
    if u.pk == request.user.pk and accion in ("toggle", "rol"):          # A2: no puede quitarse acceso a sí mismo
        messages.error(request, "No puedes desactivarte ni cambiar tu propio rol.")
        log.warning("admin %s intentó desactivarse o cambiar su propio rol", request.user.username)
        registrar_auditoria("Usuarios", "Intento bloqueado de auto-modificación",
                            f"Intentó ejecutar '{accion}' sobre su propia cuenta", request=request)
    elif accion == "toggle":
        u.is_active = not u.is_active                                    # A3: la sesión deja de ser válida
        u.save(update_fields=["is_active"])
        estado_txt = "activó" if u.is_active else "desactivó"
        log.info("admin %s %s al usuario %s", request.user.username, estado_txt, u.username)
        registrar_auditoria("Usuarios", f"Usuario {'activado' if u.is_active else 'desactivado'}",
                            f"{estado_txt.capitalize()} la cuenta '{u.username}'", request=request)
    elif accion == "rol":
        rol_ant = u.rol_nombre
        u.rol = get_object_or_404(Rol, pk=request.POST.get("rol"))
        u.save(update_fields=["rol"])
        log.info("admin %s cambió el rol de %s a %s", request.user.username, u.username, u.rol_nombre)
        registrar_auditoria("Usuarios", "Cambio de rol",
                            f"Cambió rol de '{u.username}': {rol_ant} → {u.rol_nombre}", request=request)
    elif accion == "email":
        nuevo_email = request.POST.get("email", "").strip().lower()[:254]
        try:
            validate_email(nuevo_email)
        except ValidationError:
            messages.error(request, "Ingresa un correo electrónico válido.")
            return redirect("adm_usuarios")
        if Usuario.objects.filter(email__iexact=nuevo_email).exclude(pk=u.pk).exists():
            messages.error(request, "Ese correo electrónico ya pertenece a otra cuenta.")
            return redirect("adm_usuarios")
        ant = u.email or "sin correo"
        u.email = nuevo_email
        u.save(update_fields=["email"])
        registrar_auditoria("Usuarios", "Actualización de correo",
                            f"Actualizó correo de '{u.username}': {ant} → {nuevo_email}", request=request)
        messages.success(request, f"Correo de {u.username} actualizado a {nuevo_email}.")
    elif accion == "reset":
        temporal = "Tmp" + secrets.token_urlsafe(8) + "9a"
        u.set_password(temporal)
        u.cambio_obligatorio, u.intentos_fallidos, u.bloqueado_hasta = True, 0, None
        u.save()
        log.info("admin %s restableció la contraseña de %s", request.user.username, u.username)
        registrar_auditoria("Usuarios", "Restablecimiento de contraseña",
                            f"Emitió clave temporal para '{u.username}'", request=request)
        messages.success(request, f"Contraseña temporal de {u.username} (se muestra una sola vez): {temporal}")
    return redirect("adm_usuarios")


@rol_requerido(ADM)
def adm_recetas(request, pk=None):                                       # CU11
    inst = get_object_or_404(Receta, pk=pk) if pk else None
    form = RecetaForm(request.POST or None, instance=inst)
    if request.method == "POST" and form.is_valid():
        r = form.save()
        registrar_auditoria("Recetas", "Edición de receta" if inst else "Creación de receta",
                            f"[{r.codigo_letra}] {r.nombre} ({r.min_tol}°–{r.max_tol}°, Ø{r.espesor_mm} mm {r.material})",
                            request=request)
        messages.success(request, "Receta guardada. El cambio solo afecta a inspecciones futuras.")
        return redirect("adm_recetas")
    return render(request, "admin/recetas.html", {"form": form, "editando": inst, "recetas": Receta.objects.annotate(n=Count("lotes"))})


@rol_requerido(ADM)
@require_POST
def adm_receta_toggle(request, pk):                                      # Desactivación lógica para recetas con historial
    r = get_object_or_404(Receta, pk=pk)
    r.activo = not r.activo
    r.save(update_fields=["activo"])
    log.info("admin %s %s la receta %s", request.user.username, "activó" if r.activo else "desactivó", r.nombre)
    registrar_auditoria("Recetas", f"Receta {'activada' if r.activo else 'desactivada'}",
                        f"[{r.codigo_letra}] {r.nombre}", request=request)
    return redirect("adm_recetas")


@rol_requerido(ADM)
@require_POST
def adm_receta_eliminar(request, pk):                                    # Eliminación segura (solo sin historial, respeta PROTECT)
    r = get_object_or_404(Receta, pk=pk)
    etiqueta = f"[{r.codigo_letra}] {r.nombre}"
    try:
        r.delete()
    except ProtectedError:
        messages.error(request, f"No se puede eliminar la receta {etiqueta} porque tiene lotes o inspecciones asociadas. Usa Desactivar.")
        registrar_auditoria("Recetas", "Eliminación bloqueada por integridad",
                            f"Intento de eliminar receta {etiqueta} con registros asociados", request=request)
    else:
        log.info("admin %s eliminó la receta %s", request.user.username, etiqueta)
        registrar_auditoria("Recetas", "Eliminación de receta", f"Eliminó receta sin historial {etiqueta}", request=request)
        messages.success(request, f"Receta {etiqueta} eliminada correctamente.")
    return redirect("adm_recetas")


@rol_requerido(ADM)
def adm_lotes(request):                                                  # CU12
    form = LoteForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        l = form.save()
        op_txt = f" · op. inicial: {l.operador_inicio.username}" if l.operador_inicio else ""
        registrar_auditoria("Lotes", "Apertura de lote",
                            f"Lote {l.codigo} con receta [{l.receta.codigo_letra}] {l.receta.nombre} (cant. {l.cantidad}){op_txt}",
                            request=request)
        messages.success(request, f"Lote {l.codigo} creado.")
        return redirect("adm_lotes")
    recetas_activas = Receta.objects.filter(activo=True).order_by("codigo_letra", "nombre")
    sugerencias = {str(r.pk): Lote.generar_codigo(r) for r in recetas_activas}
    return render(request, "admin/lotes.html", {
        "form": form,
        "lotes": Lote.objects.select_related("receta", "operador_inicio", "operador_activo", "operador_fin")
                     .annotate(n_insp=Count("inspecciones")).order_by("-fecha_inicio"),
        "recetas": recetas_activas,
        "sugerencias": sugerencias})


@rol_requerido(ADM)
@require_POST
def adm_lote_cerrar(request, pk):
    l = get_object_or_404(Lote, pk=pk)
    if not l.abierto:                                                    # A3
        messages.error(request, "El lote ya está cerrado.")
    else:
        l.fecha_fin = timezone.now()
        if not l.operador_fin_id:
            l.operador_fin = l.operador_activo or l.operador_inicio or request.user
        l.operador_activo = None
        l.save(update_fields=["fecha_fin", "operador_fin", "operador_activo"])
        registrar_auditoria("Lotes", "Cierre administrativo de lote",
                            f"Cerró lote {l.codigo} (op. fin: {l.operador_fin.username if l.operador_fin else '—'})",
                            request=request)
    return redirect("adm_lotes")


@rol_requerido(ADM)
@require_POST
def adm_lote_eliminar(request, pk):                                      # Eliminación segura (solo sin inspecciones, respeta PROTECT)
    l = get_object_or_404(Lote, pk=pk)
    codigo = l.codigo
    try:
        l.delete()
    except ProtectedError:
        messages.error(request, f"No se puede eliminar el lote {codigo} porque tiene inspecciones o alarmas registradas. Usa Cerrar lote.")
        registrar_auditoria("Lotes", "Eliminación bloqueada por integridad",
                            f"Intento de eliminar lote {codigo} con registros asociados", request=request)
    else:
        log.info("admin %s eliminó el lote %s", request.user.username, codigo)
        registrar_auditoria("Lotes", "Eliminación de lote", f"Eliminó lote sin inspecciones {codigo}", request=request)
        messages.success(request, f"Lote {codigo} eliminado correctamente.")
    return redirect("adm_lotes")


@rol_requerido(ADM)
def adm_tokens(request):                                                 # emisión de tokens con expiración y rotación
    form, nuevo = TokenForm(request.POST or None), request.session.pop("token_rotado_claro", None)
    if request.method == "POST" and request.POST.get("accion") == "crear" and form.is_valid():
        dias = form.cleaned_data["dias_vigencia"]
        t, nuevo = TokenApi.crear(form.cleaned_data["nombre"], request.user, dias_vigencia=dias)
        log.info("admin %s creó el token de captura #%s (%s, %s días)", request.user.username, t.pk, t.nombre, dias)
        registrar_auditoria(
            "Tokens API", "Emisión de token",
            f"Token #{t.pk} para estación '{t.nombre}' (vigencia {dias} días)", request=request,
        )
        form = TokenForm()
    return render(request, "admin/tokens.html", {
        "form": form, "nuevo": nuevo,
        "tokens": TokenApi.objects.select_related("creado_por").order_by("-fecha_creacion"),
    })


@rol_requerido(ADM)
@require_POST
def adm_token_revocar(request, pk):
    t = get_object_or_404(TokenApi, pk=pk)
    t.activo = False
    t.save(update_fields=["activo"])
    log.info("admin %s revocó el token de captura #%s (%s)", request.user.username, t.pk, t.nombre)
    registrar_auditoria("Tokens API", "Revocación de token", f"Revocó token #{t.pk} ('{t.nombre}')", request=request)
    return redirect("adm_tokens")


@rol_requerido(ADM)
@require_POST
def adm_token_rotar(request, pk):
    """Revoca el token actual y genera uno nuevo atómicamente para la misma estación."""
    anterior = get_object_or_404(TokenApi, pk=pk)
    try:
        dias = max(1, min(365, int(request.POST.get("dias_vigencia", TokenApi.DIAS_VIGENCIA_DEFECTO))))
    except ValueError:
        dias = TokenApi.DIAS_VIGENCIA_DEFECTO
    nuevo_obj, claro = TokenApi.rotar(anterior, request.user, dias_vigencia=dias)
    request.session["token_rotado_claro"] = claro
    log.info("admin %s rotó el token #%s -> #%s (%s)", request.user.username, anterior.pk, nuevo_obj.pk, anterior.nombre)
    registrar_auditoria(
        "Tokens API",
        "Rotación de token",
        f"Rotó credencial de '{anterior.nombre}': #{anterior.pk} revocado → #{nuevo_obj.pk} vigente {dias} días",
        request=request,
    )
    messages.success(request, f"Token de '{anterior.nombre}' rotado correctamente (vigencia {dias} días).")
    return redirect("adm_tokens")


@rol_requerido(ADM)
@require_GET
def adm_respaldo_json(request):
    """Descarga un respaldo estructurado JSON de datos operacionales y auditoría (sin credenciales ni hashes)."""
    ahora = timezone.localtime()
    cfg = ConfiguracionSeguridad.actual()
    payload = {
        "generado_en": ahora.isoformat(),
        "generado_por": request.user.username,
        "politica_seguridad": {
            "max_intentos_fallidos": cfg.max_intentos_fallidos,
            "minutos_bloqueo": cfg.minutos_bloqueo,
            "login_rate_limit": cfg.login_rate_limit,
            "captcha_activo": cfg.captcha_activo,
        },
        "recetas": list(Receta.objects.values(
            "id", "codigo_letra", "nombre", "espesor_mm", "material",
            "rendimiento_km", "angulo_ideal", "min_tol", "max_tol", "activo",
        )),
        "lotes": [
            {
                "codigo": l.codigo,
                "receta": l.receta.nombre,
                "operador_inicio": l.operador_inicio.username if l.operador_inicio else None,
                "operador_activo": l.operador_activo.username if l.operador_activo else None,
                "operador_fin": l.operador_fin.username if l.operador_fin else None,
                "fecha_inicio": l.fecha_inicio.isoformat(),
                "fecha_fin": l.fecha_fin.isoformat() if l.fecha_fin else None,
                "cantidad": l.cantidad,
            }
            for l in Lote.objects.select_related("receta", "operador_inicio", "operador_activo", "operador_fin").order_by("-fecha_inicio")
        ],
        "inspecciones": [
            {
                "codigo": r.codigo,
                "lote": r.lote.codigo,
                "id_batch": r.id_batch,
                "fecha": r.fecha.isoformat(),
                "angulo": r.angulo,
                "limite_min": r.limite_min,
                "limite_max": r.limite_max,
                "estado": r.estado.nombre,
                "turno": r.turno.nombre if r.turno else None,
                "operador": r.operador.username if r.operador else None,
                "carpeta": r.carpeta,
                "metricas": r.metricas,
                "estado_original": r.estado_original.nombre if r.estado_original else None,
                "revisado_por": r.revisado_por.username if r.revisado_por else None,
                "fecha_revision": r.fecha_revision.isoformat() if r.fecha_revision else None,
                "justificacion_revision": r.justificacion_revision or None,
            }
            for r in RegistroInspeccion.objects.select_related(
                "lote", "estado", "estado_original", "turno", "operador", "revisado_por"
            )[:2000]
        ],
        "observaciones": [
            {
                "inspeccion": o.registro.codigo,
                "usuario": o.usuario.username,
                "fecha": o.fecha.isoformat(),
                "tipo": o.tipo,
                "descripcion": o.descripcion,
            }
            for o in Observacion.objects.select_related("registro", "usuario")[:1000]
        ],
        "alarmas": [
            {
                "fecha": a.fecha.isoformat(),
                "nivel": a.nivel,
                "tipo": a.tipo,
                "descripcion": a.descripcion,
                "lote": a.lote.codigo if a.lote else None,
                "atendida": a.atendida,
            }
            for a in Alarma.de_proceso().select_related("lote")[:1000]
        ],
        "auditoria": [
            {
                "fecha": a.fecha.isoformat(),
                "usuario": a.usuario_nombre,
                "rol": a.rol_nombre,
                "modulo": a.modulo,
                "accion": a.accion,
                "detalle": a.detalle,
                "ip": a.ip,
            }
            for a in RegistroAuditoria.objects.all()[:1000]
        ],
    }
    registrar_auditoria(
        "Respaldo",
        "Descarga de respaldo JSON",
        f"Exportó respaldo completo ({len(payload['inspecciones'])} inspecciones, {len(payload['auditoria'])} eventos)",
        request=request,
    )
    resp = HttpResponse(json.dumps(payload, ensure_ascii=False, indent=2), content_type="application/json; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="respaldo_aza_{ahora:%Y%m%d_%H%M%S}.json"'
    return resp


@rol_requerido(ADM)
@require_POST
def adm_cargar_rafaga(request):
    """Permite cargar inspecciones simuladas desde archivo JSON/CSV o generar una ráfaga de prueba en un lote abierto."""
    modo = request.POST.get("modo", "archivo")
    items = []

    if modo == "rapida":
        lote_cod = request.POST.get("lote_codigo", "").strip()
        try:
            cantidad = max(1, min(20, int(request.POST.get("cantidad", "5"))))
            centro = float(request.POST.get("centro", "12.5"))
            dispersion = max(0.0, min(5.0, float(request.POST.get("dispersion", "0.35"))))
        except ValueError:
            messages.error(request, "Parámetros numéricos inválidos para la simulación.")
            return redirect("adm_lotes")
        lote_obj = Lote.objects.filter(codigo=lote_cod, fecha_fin__isnull=True).first()
        if not lote_obj:
            messages.error(request, "Selecciona un lote abierto válido para simular.")
            return redirect("adm_lotes")
        ahora = timezone.now()
        sufijo = f"{ahora:%H%M%S}"
        for i in range(1, cantidad + 1):
            ang = round(max(0.0, min(360.0, random.gauss(centro, dispersion))), 2)  # nosec B311 - simulación académica
            bid = f"{lote_obj.codigo}-WEB{i:02d}_{sufijo}"[:50]
            items.append({
                "lote": lote_obj.codigo,
                "id_batch": bid,
                "angulo": ang,
                "carpeta": f"RESULTADOS/{ahora:%Y-%m-%d}/{bid}",
                "metricas": {
                    "total_frames": 130,
                    "scene": "oscura",
                    "exit_confidence": "ALTA",
                    "circle_method": "hough",
                    "circle_radius": 310.0,
                    "exit_angle_deg": ang,
                    "angle_confidence": "ALTA",
                    "origen": "carga_web",
                },
            })
    else:
        archivo = request.FILES.get("archivo")
        if not archivo:
            messages.error(request, "Selecciona un archivo .json o .csv con las lecturas a cargar.")
            return redirect("adm_lotes")
        if archivo.size > 250_000:
            messages.error(request, "El archivo supera el límite de 250 KB.")
            return redirect("adm_lotes")
        raw = archivo.read().decode("utf-8-sig", errors="replace")
        nombre = (archivo.name or "").lower()
        if nombre.endswith(".json"):
            try:
                parsed = json.loads(raw)
                items = parsed if isinstance(parsed, list) else [parsed]
            except json.JSONDecodeError:
                messages.error(request, "El archivo JSON no tiene un formato válido.")
                return redirect("adm_lotes")
        elif nombre.endswith(".csv"):
            reader = csv.DictReader(io.StringIO(raw))
            for row in reader:
                try:
                    ang = float(row.get("angulo", ""))
                except ValueError:
                    ang = row.get("angulo")
                items.append({
                    "lote": (row.get("lote") or "").strip(),
                    "id_batch": (row.get("id_batch") or "").strip(),
                    "angulo": ang,
                    "carpeta": (row.get("carpeta") or "").strip(),
                })
        else:
            messages.error(request, "Solo se aceptan archivos .json o .csv.")
            return redirect("adm_lotes")
        if len(items) > 200:
            messages.error(request, "Máximo 200 inspecciones por carga.")
            return redirect("adm_lotes")

    ok_n, err_n, derivas, primer_error = 0, 0, 0, None
    for it in items:
        code, body = registrar_desde_payload(it, fuente=f"Web:{request.user.username}")
        if code == 201:
            ok_n += 1
            if body.get("deriva"):
                derivas += 1
        else:
            err_n += 1
            if not primer_error:
                primer_error = body.get("error", f"HTTP {code}")

    registrar_auditoria(
        "Inspecciones",
        "Carga de ráfaga desde web",
        f"Modo '{modo}': {ok_n} registradas, {err_n} rechazadas por validación/duplicado, {derivas} derivas detectadas",
        request=request,
    )
    if ok_n:
        extra = f" · ⚠ {derivas} alerta(s) de deriva de proceso" if derivas else ""
        omit = f" ({err_n} omitidas: {primer_error})" if err_n else ""
        messages.success(request, f"Se registraron {ok_n} inspecciones correctamente{omit}{extra}.")
    else:
        messages.error(request, f"No se pudo registrar ninguna inspección ({primer_error or 'archivo vacío'}).")
    return redirect("adm_lotes")
