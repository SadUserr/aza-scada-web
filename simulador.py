"""Simulador del sistema de captura APP-AZA con almacenamiento temporal y reenvío automático (store-and-forward).
Reemplaza a APP-AZA cuando no hay cámara; envía el mismo formato JSON (incluido «metricas»).
Si se interrumpe la conectividad con el servidor, guarda las mediciones en una cola SQLite local y las
reenvía automáticamente al restablecerse la red (aprovechando la idempotencia lote + id_batch).

Uso:
  python simulador.py --token <TOKEN> --lote LT-DEMO-01 [--url http://127.0.0.1:8000] [--n 10] [--cada 3]
  python simulador.py --token <TOKEN> --url https://aza-scada-web.onrender.com --reenviar
  python simulador.py --estado-cola
"""
import argparse
from contextlib import closing
import json
import random
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone


class ColaLocal:
    """Buffer persistente SQLite (store-and-forward) para cortes de red entre Jetson/simulador y servidor."""

    def __init__(self, ruta=".cola_pendientes.db"):
        self.ruta = ruta
        with closing(sqlite3.connect(self.ruta)) as c, c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS cola ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "creado_en TEXT NOT NULL, "
                "payload TEXT NOT NULL)"
            )

    def encolar(self, payload: dict) -> int:
        with closing(sqlite3.connect(self.ruta)) as c, c:
            cur = c.execute(
                "INSERT INTO cola (creado_en, payload) VALUES (?, ?)",
                (datetime.now(timezone.utc).isoformat(), json.dumps(payload)),
            )
            return cur.lastrowid

    def listar(self) -> list[tuple[int, dict]]:
        with closing(sqlite3.connect(self.ruta)) as c:
            rows = c.execute("SELECT id, payload FROM cola ORDER BY id ASC").fetchall()
        return [(rid, json.loads(raw)) for rid, raw in rows]

    def eliminar(self, row_id: int) -> None:
        with closing(sqlite3.connect(self.ruta)) as c, c:
            c.execute("DELETE FROM cola WHERE id = ?", (row_id,))

    def contar(self) -> int:
        with closing(sqlite3.connect(self.ruta)) as c:
            return c.execute("SELECT COUNT(*) FROM cola").fetchone()[0]


def enviar_uno(url: str, token: str, payload: dict, timeout: int = 10) -> tuple[int | None, str]:
    """Envía una inspección a POST /api/inspecciones. Devuelve (http_status | None si sin red, cuerpo)."""
    endpoint = url.rstrip("/") + "/api/inspecciones"
    req = urllib.request.Request(
        endpoint,
        json.dumps(payload).encode("utf-8"),
        {"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, str(e)


def drenar_cola(url: str, token: str, cola: ColaLocal, timeout: int = 10) -> tuple[int, int]:
    """Reenvía FIFO los registros pendientes. Retorna (enviados_o_idempotentes, restantes)."""
    enviados = 0
    for row_id, payload in cola.listar():
        status, body = enviar_uno(url, token, payload, timeout=timeout)
        if status in (201, 409):
            cola.eliminar(row_id)
            enviados += 1
            print(f"[REENVÍO OK] #{row_id} -> HTTP {status} {body}")
        elif status is None or status >= 500:
            print(f"[REENVÍO PENDIENTE] Sin conectividad ({status or 'RED'}): {body}")
            break
        else:
            # Error de validación definitivo (400/401/404/422): no bloquea la cola indefinidamente si es 400/422
            if status in (400, 422):
                cola.eliminar(row_id)
            print(f"[REENVÍO DETENIDO] #{row_id} -> HTTP {status} {body}")
            if status == 401:
                break
    return enviados, cola.contar()


def construir_payload(lote: str, indice: int, centro: float) -> dict:
    ahora = datetime.now(timezone.utc)
    angulo = round(max(0.0, min(360.0, random.gauss(centro, 0.5))), 2)
    trigger = f"{lote}-B{indice:03d}_{ahora:%H%M%S}"[:50]
    return {
        "lote": lote,
        "id_batch": trigger,
        "angulo": angulo,
        "fecha": ahora.isoformat(),
        "carpeta": f"RESULTADOS/{ahora:%Y-%m-%d}/{trigger}",
        "metricas": {
            "total_frames": 200,
            "scene": "oscura",
            "exit_confidence": "ALTA",
            "circle_method": "hough",
            "circle_radius": round(random.uniform(300, 320), 1),
            "exit_angle_deg": angulo,
            "angle_confidence": random.choice(["ALTA", "ALTA", "MEDIA"]),
            "origen": "simulador",
        },
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--token", default="")
    p.add_argument("--lote", default="")
    p.add_argument("--url", default="http://127.0.0.1:8000")
    p.add_argument("--n", type=int, default=10)
    p.add_argument("--cada", type=float, default=3.0)
    p.add_argument("--centro", type=float, default=12.5)
    p.add_argument("--cola", default=".cola_pendientes.db", help="Archivo SQLite para buffer store-and-forward")
    p.add_argument("--reenviar", action="store_true", help="Reenvía únicamente las mediciones en cola y sale")
    p.add_argument("--estado-cola", action="store_true", help="Muestra cuántas mediciones están en cola y sale")
    a = p.parse_args()

    cola = ColaLocal(a.cola)
    if a.estado_cola:
        print(f"Mediciones pendientes en cola ({a.cola}): {cola.contar()}")
        return

    if not a.token:
        p.error("--token es obligatorio para enviar o reenviar mediciones.")

    # Siempre intentar drenar primero los pendientes de cortes anteriores
    if cola.contar() > 0:
        print(f"Detectadas {cola.contar()} mediciones en buffer local. Reenviando...")
        env, rest = drenar_cola(a.url, a.token, cola)
        print(f"Buffer procesado: {env} reenviadas, {rest} pendientes.")
    if a.reenviar:
        return

    if not a.lote:
        p.error("--lote es obligatorio cuando no se usa --reenviar ni --estado-cola.")

    for i in range(1, a.n + 1):
        body = construir_payload(a.lote, i, a.centro)
        status, resp = enviar_uno(a.url, a.token, body)
        if status is None or status >= 500:
            rid = cola.encolar(body)
            print(f"[BUFFER OFFLINE #{rid}] Sin conectividad con {a.url} ({status or 'RED'}). Guardado para reenvío automático.")
        else:
            print(status, resp)
            if status == 201 and cola.contar() > 0:
                drenar_cola(a.url, a.token, cola)
        if i < a.n:
            time.sleep(a.cada)


if __name__ == "__main__":
    main()
