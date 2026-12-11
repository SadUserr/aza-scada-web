"""Restaura un respaldo JSON generado por /administracion/respaldo/ verificando integridad referencial."""
import json
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from cuentas.models import ConfiguracionSeguridad, Usuario
from trazabilidad.models import Alarma, EstadoInspeccion, Lote, Observacion, Receta, RegistroInspeccion, Turno


def _dt(val):
    if not val:
        return None
    d = parse_datetime(str(val))
    if d and timezone.is_naive(d):
        return timezone.make_aware(d)
    return d


class Command(BaseCommand):
    help = "Restaura recetas, lotes, inspecciones, observaciones, alarmas y política desde un respaldo JSON."

    def add_arguments(self, parser):
        parser.add_argument("archivo", help="Ruta al archivo respaldo_aza_*.json")
        parser.add_argument("--dry-run", action="store_true", help="Valida el archivo sin escribir en base de datos")

    def handle(self, *args, **opts):
        ruta = Path(opts["archivo"])
        if not ruta.is_file():
            raise CommandError(f"Archivo de respaldo no encontrado: {ruta}")
        try:
            data = json.loads(ruta.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CommandError(f"JSON inválido: {exc}") from exc

        for clave in ("recetas", "lotes", "inspecciones"):
            if clave not in data or not isinstance(data[clave], list):
                raise CommandError(f"Estructura de respaldo inválida: falta lista '{clave}'.")

        if opts["dry_run"]:
            self.stdout.write(
                f"[DRY-RUN OK] Recetas: {len(data['recetas'])} · Lotes: {len(data['lotes'])} · "
                f"Inspecciones: {len(data['inspecciones'])} · Observaciones: {len(data.get('observaciones', []))}"
            )
            return

        usuarios = {u.username: u for u in Usuario.objects.all()}
        estados = {e.nombre: e for e in EstadoInspeccion.objects.all()}
        turnos = {t.nombre: t for t in Turno.objects.all()}

        conteos = {"recetas": 0, "lotes": 0, "inspecciones": 0, "observaciones": 0, "alarmas": 0}
        with transaction.atomic():
            # 1) Política de seguridad
            pol = data.get("politica_seguridad")
            if isinstance(pol, dict):
                cfg = ConfiguracionSeguridad.actual()
                for campo in ("max_intentos_fallidos", "minutos_bloqueo", "login_rate_limit", "captcha_activo"):
                    if campo in pol:
                        setattr(cfg, campo, pol[campo])
                cfg.save()

            # 2) Recetas
            rec_map = {}
            for r in data["recetas"]:
                obj, _ = Receta.objects.update_or_create(
                    nombre=r["nombre"],
                    defaults={
                        "codigo_letra": r.get("codigo_letra", "A"),
                        "espesor_mm": r["espesor_mm"],
                        "material": r["material"],
                        "rendimiento_km": r.get("rendimiento_km", 6.0),
                        "angulo_ideal": r.get("angulo_ideal"),
                        "min_tol": r["min_tol"],
                        "max_tol": r["max_tol"],
                        "activo": r.get("activo", True),
                    },
                )
                rec_map[obj.nombre] = obj
                conteos["recetas"] += 1

            # 3) Lotes
            lote_map = {}
            for l in data["lotes"]:
                rec = rec_map.get(l["receta"]) or Receta.objects.filter(nombre=l["receta"]).first()
                if not rec:
                    continue
                obj, _ = Lote.objects.update_or_create(
                    codigo=l["codigo"],
                    defaults={
                        "receta": rec,
                        "operador_inicio": usuarios.get(l.get("operador_inicio")),
                        "operador_activo": usuarios.get(l.get("operador_activo")),
                        "operador_fin": usuarios.get(l.get("operador_fin")),
                        "fecha_inicio": _dt(l.get("fecha_inicio")) or timezone.now(),
                        "fecha_fin": _dt(l.get("fecha_fin")),
                        "cantidad": l.get("cantidad", 0),
                    },
                )
                lote_map[obj.codigo] = obj
                conteos["lotes"] += 1

            # 4) Inspecciones (mapeando código antiguo -> objeto restaurado)
            insp_por_codigo = {}
            for it in data["inspecciones"]:
                lote = lote_map.get(it["lote"]) or Lote.objects.filter(codigo=it["lote"]).first()
                if not lote:
                    continue
                est_nom = it.get("estado") or RegistroInspeccion.APROBADO
                est = estados.get(est_nom) or EstadoInspeccion.objects.get_or_create(nombre=est_nom)[0]
                estados[est_nom] = est
                est_orig_nom = it.get("estado_original")
                est_orig = None
                if est_orig_nom:
                    est_orig = estados.get(est_orig_nom) or EstadoInspeccion.objects.get_or_create(nombre=est_orig_nom)[0]
                    estados[est_orig_nom] = est_orig
                obj, _ = RegistroInspeccion.objects.get_or_create(
                    lote=lote,
                    id_batch=it["id_batch"],
                    defaults={
                        "fecha": _dt(it.get("fecha")) or timezone.now(),
                        "angulo": it["angulo"],
                        "receta": lote.receta,
                        "limite_min": it.get("limite_min"),
                        "limite_max": it.get("limite_max"),
                        "estado": est,
                        "estado_original": est_orig,
                        "revisado_por": usuarios.get(it.get("revisado_por")),
                        "fecha_revision": _dt(it.get("fecha_revision")),
                        "justificacion_revision": it.get("justificacion_revision") or "",
                        "turno": turnos.get(it.get("turno")),
                        "operador": usuarios.get(it.get("operador")),
                        "carpeta": it.get("carpeta") or "",
                        "metricas": it.get("metricas"),
                    },
                )
                if it.get("codigo"):
                    insp_por_codigo[it["codigo"]] = obj
                conteos["inspecciones"] += 1

            # 5) Observaciones
            for o in data.get("observaciones", []):
                reg = insp_por_codigo.get(o.get("inspeccion"))
                usr = usuarios.get(o.get("usuario"))
                if reg and usr:
                    Observacion.objects.get_or_create(
                        registro=reg,
                        usuario=usr,
                        tipo=o.get("tipo", "nota"),
                        descripcion=o.get("descripcion", ""),
                    )
                    conteos["observaciones"] += 1

            # 6) Alarmas
            for a in data.get("alarmas", []):
                lote = lote_map.get(a.get("lote"))
                dt_a = _dt(a.get("fecha")) or timezone.now()
                Alarma.objects.get_or_create(
                    fecha=dt_a,
                    nivel=a.get("nivel", Alarma.INFORMATIVA),
                    tipo=a.get("tipo", "rechazado"),
                    descripcion=a.get("descripcion", ""),
                    lote=lote,
                    defaults={"atendida": bool(a.get("atendida", False))},
                )
                conteos["alarmas"] += 1

        self.stdout.write(self.style.SUCCESS(
            f"Restauración completada: {conteos['recetas']} recetas, {conteos['lotes']} lotes, "
            f"{conteos['inspecciones']} inspecciones, {conteos['observaciones']} observaciones, "
            f"{conteos['alarmas']} alarmas."
        ))
