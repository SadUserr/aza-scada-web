"""Datos de demostración: 3 operadores por turno, recetas con letra, lotes con receta obligatoria, 40 inspecciones y auditoría."""
import random
import secrets
from datetime import time, timedelta
from django.core.management.base import BaseCommand
from django.utils import timezone

from cuentas.models import Rol, Usuario
from trazabilidad.models import EstadoInspeccion, Lote, Receta, RegistroAuditoria, RegistroInspeccion, TokenApi, Turno


def metricas_demo(i, angulo):
    """Mismo formato que el metricas.json que escribe APP-AZA (SequenceAnalysisResult)."""
    return {
        "total_frames": 130,
        "scene": "oscura",
        "mean_background": round(random.uniform(18, 26), 2),
        "first_exit_frame": random.randint(30, 60),
        "exit_confidence": "ALTA",
        "circle_cx": round(random.uniform(610, 640), 1),
        "circle_cy": round(random.uniform(500, 520), 1),
        "circle_radius": round(random.uniform(300, 320), 1),
        "circle_method": "hough",
        "circle_support_frames": random.randint(8, 20),
        "angle_frame": random.randint(60, 90),
        "exit_angle_deg": angulo,
        "angle_confidence": "ALTA" if i % 7 else "MEDIA",
        "diagnostic_path": f"Trigger_{i:04d}/resultado_analisis.png",
    }


class Command(BaseCommand):
    help = "Carga datos de ejemplo realistas de los 3 turnos y operadores (solo desarrollo). Usa --cantidad N."

    def add_arguments(self, parser):
        parser.add_argument(
            "--cantidad",
            type=int,
            default=120,
            help="Cantidad de inspecciones de demostración a generar (por defecto 120; admite hasta 50000).",
        )

    def handle(self, *a, **kw):
        cantidad = max(1, min(50_000, int(kw.get("cantidad") or 120)))
        for n in (Rol.OPERADOR, Rol.SUPERVISOR, Rol.ADMINISTRADOR):
            Rol.objects.get_or_create(nombre=n)
        r6, _ = Receta.objects.get_or_create(
            nombre="TF-6 mm",
            defaults={
                "codigo_letra": "A", "min_tol": 12.0, "max_tol": 13.0, "angulo_ideal": 12.5,
                "espesor_mm": 6.0, "material": "SAE 1008", "rendimiento_km": 8.0,
            },
        )
        if r6.codigo_letra != "A" or r6.rendimiento_km != 8.0 or r6.angulo_ideal is None:
            r6.codigo_letra, r6.rendimiento_km, r6.angulo_ideal = "A", 8.0, 12.5
            r6.save(update_fields=["codigo_letra", "rendimiento_km", "angulo_ideal"])
        r10, _ = Receta.objects.get_or_create(
            nombre="TF-10 mm",
            defaults={
                "codigo_letra": "B", "min_tol": 16.0, "max_tol": 17.0, "angulo_ideal": 16.5,
                "espesor_mm": 10.0, "material": "SAE 1010", "rendimiento_km": 3.0,
            },
        )
        if r10.codigo_letra != "B" or r10.rendimiento_km != 3.0 or r10.angulo_ideal is None:
            r10.codigo_letra, r10.rendimiento_km, r10.angulo_ideal = "B", 3.0, 16.5
            r10.save(update_fields=["codigo_letra", "rendimiento_km", "angulo_ideal"])

        admin = Usuario.objects.filter(rol__nombre=Rol.ADMINISTRADOR).first()
        if admin is None:
            self.stderr.write("Primero ejecuta init_aza (necesita un administrador).")
            return

        if not admin.email:
            admin.email = f"{admin.username}@aza.local"
            admin.save(update_fields=["email"])

        ops = {}
        op_specs = (
            ("operador1", "Operador Turno Mañana"),
            ("operador2", "Operador Turno Tarde"),
            ("operador3", "Operador Turno Noche"),
        )
        for username, nombre in op_specs:
            u = Usuario.objects.filter(username=username).first()
            if not u:
                pwd = "Tmp" + secrets.token_urlsafe(6) + "9a"
                u = Usuario(username=username, nombre_completo=nombre, email=f"{username}@aza.local",
                            rol=Rol.objects.get(nombre=Rol.OPERADOR), cambio_obligatorio=True)
                u.set_password(pwd)
                u.save()
            elif not u.email:
                u.email = f"{username}@aza.local"
                u.save(update_fields=["email"])
            ops[username] = u

        sup = Usuario.objects.filter(username="supervisor1").first()
        if not sup:
            u = Usuario(username="supervisor1", nombre_completo="Supervisor de Calidad", email="supervisor1@aza.local",
                        rol=Rol.objects.get(nombre=Rol.SUPERVISOR), cambio_obligatorio=True)
            u.set_password("Tmp" + secrets.token_urlsafe(6) + "9a")
            u.save()
        elif not sup.email:
            sup.email = "supervisor1@aza.local"
            sup.save(update_fields=["email"])

        ahora = timezone.now()
        l1, _ = Lote.objects.get_or_create(
            codigo="LT-DEMO-01",
            defaults={
                "receta": r6,
                "operador_inicio": ops["operador1"],
                "operador_activo": ops["operador1"],
                "cantidad": 2400,
                "fecha_inicio": ahora - timedelta(hours=20),
            },
        )
        Lote.objects.get_or_create(
            codigo="LT-DEMO-00",
            defaults={
                "receta": r10,
                "operador_inicio": ops["operador2"],
                "operador_fin": ops["operador3"],
                "cantidad": 1800,
                "fecha_inicio": ahora - timedelta(days=1, hours=10),
                "fecha_fin": ahora - timedelta(hours=18),
            },
        )

        _, token = TokenApi.crear("Nodo Jetson · Línea 1", admin)
        self.stdout.write(self.style.SUCCESS(f"Token de captura: {token}"))

        for est in (RegistroInspeccion.APROBADO, RegistroInspeccion.RECHAZADO):
            EstadoInspeccion.objects.get_or_create(nombre=est)
        for t_nom, t_ini, t_fin in (("Mañana", time(6), time(14)), ("Tarde", time(14), time(22)), ("Noche", time(22), time(6))):
            Turno.objects.get_or_create(nombre=t_nom, defaults={"hora_inicio": t_ini, "hora_fin": t_fin})

        estados = {e.nombre: e for e in EstadoInspeccion.objects.all()}
        turnos = list(Turno.objects.all())
        turno_op = {"Mañana": ops["operador1"], "Tarde": ops["operador2"], "Noche": ops["operador3"]}

        l0 = Lote.objects.get(codigo="LT-DEMO-00")
        existentes = set(
            RegistroInspeccion.objects.filter(lote__in=[l0, l1]).values_list("lote_id", "id_batch")
        )
        random.seed(7)
        lote_corte = max(10, cantidad // 4)
        paso_min = max(1, int((7 * 24 * 60) / max(cantidad, 1)))
        nuevos = []
        for i in range(1, cantidad + 1):
            # Repartir a lo largo de los últimos 7 días para poblar los 3 turnos, 3 operadores e informes
            dt = ahora - timedelta(minutes=(cantidad + 1 - i) * paso_min)
            h = timezone.localtime(dt).time()
            turno = next((t for t in turnos if t.incluye(h)), None)
            op = turno_op.get(turno.nombre, ops["operador1"]) if turno else ops["operador1"]
            lote_obj = l1 if i > lote_corte else l0
            rec = lote_obj.receta
            ang = round(random.gauss(rec.ideal_calculado, 0.45), 2)
            ang = max(0.0, min(360.0, ang))
            est_name = RegistroInspeccion.APROBADO if (rec.min_tol <= ang <= rec.max_tol) else RegistroInspeccion.RECHAZADO
            batch_id = f"{lote_obj.codigo}-B{i:05d}" if cantidad > 999 else f"{lote_obj.codigo}-B{i:03d}"
            if (lote_obj.pk, batch_id) in existentes:
                continue
            nuevos.append(
                RegistroInspeccion(
                    lote=lote_obj,
                    id_batch=batch_id,
                    fecha=dt,
                    angulo=ang,
                    receta=rec,
                    limite_min=rec.min_tol,
                    limite_max=rec.max_tol,
                    estado=estados[est_name],
                    turno=turno,
                    operador=op,
                    carpeta=f"RESULTADOS/{dt:%Y-%m-%d}/{batch_id}",
                    metricas=metricas_demo(i, ang) if cantidad <= 1000 else {"angle_confidence": "ALTA", "origen": "benchmark"},
                )
            )
            if len(nuevos) >= 2000:
                RegistroInspeccion.objects.bulk_create(nuevos, ignore_conflicts=True)
                nuevos.clear()
        if nuevos:
            RegistroInspeccion.objects.bulk_create(nuevos, ignore_conflicts=True)

        if not RegistroAuditoria.objects.exists():
            RegistroAuditoria.objects.create(
                usuario=admin, usuario_nombre=admin.username, rol_nombre="Administrador",
                modulo="Lotes", accion="Apertura de lote",
                detalle=f"Lote {l1.codigo} abierto con receta [{r6.codigo_letra}] {r6.nombre}",
                ip="127.0.0.1",
            )
            RegistroAuditoria.objects.create(
                usuario=ops["operador1"], usuario_nombre=ops["operador1"].username, rol_nombre="Operador",
                modulo="Operación en Línea", accion="Inicio / Relevo de lote",
                detalle=f"Operador {ops['operador1'].username} inició turno en lote {l1.codigo}",
                ip="127.0.0.1",
            )

        self.stdout.write("Listo: 40 inspecciones distribuidas en los 3 turnos y 3 operadores.")
