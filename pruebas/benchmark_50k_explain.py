"""Benchmark de rendimiento con 50.000 inspecciones y evidencia EXPLAIN ANALYZE / EXPLAIN QUERY PLAN.
Funciona tanto sobre PostgreSQL (Supabase/local con DB_NAME) como sobre SQLite temporal aislado.

Uso:
  python pruebas/benchmark_50k_explain.py                  # corre sobre copia SQLite temporal (no toca db.sqlite3)
  python pruebas/benchmark_50k_explain.py --cantidad 50000 --usar-bd-actual   # corre sobre PostgreSQL configurado y limpia el lote al finalizar
"""
import argparse
import os
import random
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--cantidad", type=int, default=50_000)
    p.add_argument("--usar-bd-actual", action="store_true", help="Usa la BD configurada en entorno (ej. PostgreSQL) y limpia el lote sintético al terminar")
    args = p.parse_args()

    tmp_dir = None
    if not args.usar_bd_actual:
        os.environ.pop("DB_NAME", None)
        os.environ.pop("DATABASE_URL", None)
        os.environ["DJANGO_DEBUG"] = "1"

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "aza.settings")
    import django
    from django.conf import settings
    if not args.usar_bd_actual:
        tmp_dir = tempfile.TemporaryDirectory()
        settings.DATABASES["default"]["NAME"] = str(Path(tmp_dir.name) / "bench_50k.sqlite3")

    django.setup()
    from django.core.management import call_command
    from django.db import connection
    from django.utils import timezone
    from cuentas.models import Rol, Usuario
    from trazabilidad.models import EstadoInspeccion, Lote, Receta, RegistroInspeccion, Turno

    if not args.usar_bd_actual:
        call_command("migrate", verbosity=0)

    engine = "postgresql" if "postgresql" in connection.settings_dict["ENGINE"] else "sqlite"
    print("=" * 72)
    print(f"BENCHMARK {args.cantidad:,} REGISTROS · MOTOR: {engine.upper()}")
    print("=" * 72)

    rol_op, _ = Rol.objects.get_or_create(nombre=Rol.OPERADOR)
    op, _ = Usuario.objects.get_or_create(username="op_bench", defaults={"nombre_completo": "Operador Bench", "rol": rol_op})
    rec, _ = Receta.objects.get_or_create(
        nombre="TF-BENCH-6",
        defaults={"codigo_letra": "X", "espesor_mm": 6.0, "material": "SAE 1008", "rendimiento_km": 8.0, "min_tol": 12.0, "max_tol": 13.0},
    )
    est_ap, _ = EstadoInspeccion.objects.get_or_create(nombre=RegistroInspeccion.APROBADO)
    est_re, _ = EstadoInspeccion.objects.get_or_create(nombre=RegistroInspeccion.RECHAZADO)
    turno = Turno.objects.first()
    lote, _ = Lote.objects.get_or_create(codigo="LT-BENCH-50K", defaults={"receta": rec, "operador_inicio": op, "operador_activo": op})

    t_seed0 = time.perf_counter()
    ahora = timezone.now()
    random.seed(42)
    lote_objs = []
    for i in range(1, args.cantidad + 1):
        dt = ahora - timedelta(seconds=i * 30)
        ang = round(random.gauss(12.5, 0.4), 2)
        lote_objs.append(
            RegistroInspeccion(
                lote=lote,
                id_batch=f"BN-{i:06d}",
                fecha=dt,
                angulo=max(0.0, min(360.0, ang)),
                receta=rec,
                limite_min=12.0,
                limite_max=13.0,
                estado=est_ap if 12.0 <= ang <= 13.0 else est_re,
                turno=turno,
                operador=op,
                carpeta=f"BENCH/{i:06d}",
            )
        )
        if len(lote_objs) >= 5000:
            RegistroInspeccion.objects.bulk_create(lote_objs, ignore_conflicts=True)
            lote_objs.clear()
    if lote_objs:
        RegistroInspeccion.objects.bulk_create(lote_objs, ignore_conflicts=True)
    print(f"Carga masiva ({args.cantidad:,} filas): {(time.perf_counter() - t_seed0):.2f} s\n")

    desde_7d = ahora - timedelta(days=7)
    consultas = [
        ("Q1 · Filtro por fecha (idx_inspeccion_fecha)",
         "SELECT id, angulo FROM trazabilidad_registroinspeccion WHERE fecha >= %s ORDER BY fecha DESC LIMIT 50",
         [desde_7d]),
        ("Q2 · Trazabilidad por lote + orden fecha (idx_inspeccion_lote)",
         "SELECT id, id_batch, angulo FROM trazabilidad_registroinspeccion WHERE lote_id = %s ORDER BY fecha DESC LIMIT 50",
         [lote.pk]),
        ("Q3 · Filtro compuesto estado + fecha (idx_inspeccion_estado_fecha)",
         "SELECT COUNT(*) FROM trazabilidad_registroinspeccion WHERE estado_id = %s AND fecha >= %s",
         [est_re.pk, desde_7d]),
        ("Q4 · Comparativa SIN índice (búsqueda en texto carpeta)",
         "SELECT COUNT(*) FROM trazabilidad_registroinspeccion WHERE carpeta LIKE %s",
         ["%04999%"]),
    ]

    with connection.cursor() as cur:
        if engine == "postgresql":
            cur.execute("ANALYZE trazabilidad_registroinspeccion")
        for titulo, sql, params in consultas:
            t0 = time.perf_counter()
            cur.execute(sql, params)
            cur.fetchall()
            ms = (time.perf_counter() - t0) * 1000
            explain_sql = f"EXPLAIN ANALYZE {sql}" if engine == "postgresql" else f"EXPLAIN QUERY PLAN {sql}"
            cur.execute(explain_sql, params)
            plan = "\n    ".join(" | ".join(str(col) for col in row) for row in cur.fetchall())
            print(f"[{titulo}] -> {ms:.2f} ms")
            print(f"    {plan}\n")

    if args.usar_bd_actual:
        RegistroInspeccion.objects.filter(lote=lote).delete()
        lote.delete()
        rec.delete()
        print("Limpieza de lote sintético LT-BENCH-50K completada.")
    elif tmp_dir:
        connection.close()
        tmp_dir.cleanup()


if __name__ == "__main__":
    main()
