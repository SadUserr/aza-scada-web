"""Plan de pruebas del informe (apartado 9). Cada prueba lleva el ID del caso de prueba (PU, PI, PS, PF)
para que el resultado de `python manage.py test -v 2` se pueda trasladar directo a las tablas 42 a 45."""
import json
import re
from datetime import datetime, time, timedelta

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.db import IntegrityError
from django.db.models import ProtectedError
from django.test import Client, TestCase
from django.utils import timezone

from cuentas.models import ConfiguracionSeguridad, Rol, Usuario
from cuentas.politica import validar_politica
from .forms import LoteForm, UsuarioForm
from .models import Alarma, EstadoInspeccion, Lote, Observacion, Receta, RegistroAuditoria, RegistroInspeccion, TokenApi, Turno
from .services import evaluar_estado, validar_datos

CLAVE = "Clave#Segura2026"


def mk_user(username, rol, pwd=CLAVE, cambio=False, email=None):
    r, _ = Rol.objects.get_or_create(nombre=rol)
    u = Usuario(
        username=username,
        nombre_completo=username.title(),
        email=email if email is not None else f"{username}@aza.local",
        rol=r,
        cambio_obligatorio=cambio,
    )
    u.set_password(pwd)
    u.save()
    return u


def mk_receta(nombre="TF-6", lo=12.0, hi=13.0, letra="A"):
    return Receta.objects.create(codigo_letra=letra, nombre=nombre, espesor_mm=6.0, material="SAE 1008", min_tol=lo, max_tol=hi)


def mk_registro(lote, batch, angulo, estado="Aprobado", **kw):
    return RegistroInspeccion.objects.create(
        lote=lote, id_batch=batch, angulo=angulo, receta=lote.receta, estado=EstadoInspeccion.objects.get(nombre=estado),
        limite_min=lote.receta.min_tol if lote.receta else None, limite_max=lote.receta.max_tol if lote.receta else None, **kw)


def login(username, pwd=CLAVE):
    c = Client()
    c.post("/login/", {"username": username, "password": pwd})
    return c


class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.op, self.sup, self.adm = mk_user("op", "Operador"), mk_user("sup", "Supervisor"), mk_user("adm", "Administrador")
        self.receta = mk_receta()
        self.lote = Lote.objects.create(codigo="L1", receta=self.receta)
        _, self.tok = TokenApi.crear("Simulador", self.adm)

    def api(self, body, tok=None, raw=None):
        h = {} if tok == "" else {"HTTP_AUTHORIZATION": f"Bearer {self.tok if tok is None else tok}"}
        return Client().post("/api/inspecciones", raw if raw is not None else json.dumps(body),
                             content_type="application/json", **h)


# ============================================================ Pruebas unitarias (Tabla 42)
class PruebasUnitarias(Base):
    def test_PU01_angulo_dentro_de_tolerancia(self):
        self.assertEqual(evaluar_estado(12.5, self.receta)[0], "Aprobado")

    def test_PU02_angulo_sobre_limite_superior(self):
        self.assertEqual(evaluar_estado(13.4, self.receta)[0], "Rechazado")

    def test_PU03_angulo_bajo_limite_inferior(self):
        self.assertEqual(evaluar_estado(11.6, self.receta)[0], "Rechazado")

    def test_PU04_lote_requiere_receta(self):
        self.assertFalse(LoteForm({"codigo": "L-SIN", "cantidad": 10}).is_valid())
        with self.assertRaises(IntegrityError):
            Lote.objects.create(codigo="L-SIN")

    def test_PU05_angulo_igual_al_minimo(self):
        self.assertEqual(evaluar_estado(12.0, self.receta)[0], "Aprobado")

    def test_PU06_angulo_igual_al_maximo(self):
        self.assertEqual(evaluar_estado(13.0, self.receta)[0], "Aprobado")

    def test_PU07_angulo_fuera_de_rango_fisico(self):
        for ang in (-0.1, 360.1, float("nan")):
            datos, error = validar_datos({"lote": "L1", "id_batch": "B", "angulo": ang})
            self.assertIsNone(datos)
            self.assertTrue(error.startswith("angulo"))

    def test_PU08_hash_genera_sal_unica(self):
        u2 = mk_user("op2", "Operador")
        self.assertNotEqual(self.op.password, u2.password)
        self.assertTrue(self.op.password.startswith("pbkdf2_sha256$600000$"))

    def test_PU09_verificacion_contrasena_correcta(self):
        self.assertTrue(self.op.check_password(CLAVE))

    def test_PU10_verificacion_contrasena_incorrecta(self):
        self.assertFalse(self.op.check_password("otra"))

    def test_PU11_contrasena_incumple_politica(self):
        fallos = validar_politica("abc123")
        self.assertEqual(len(fallos), 3)                       # largo, combinación y carácter especial
        self.assertIn("Debe ser distinta de la contraseña temporal", validar_politica("Temporal#2026x", "Temporal#2026x"))
        self.assertEqual(validar_politica("Nueva#Clave2026", "Temporal1"), [])

    def test_PU12_bloqueo_tras_intentos_fallidos(self):
        c = Client()
        for _ in range(settings.MAX_INTENTOS_FALLIDOS):
            c.post("/login/", {"username": "op", "password": "mala"})
        self.op.refresh_from_db()
        self.assertTrue(self.op.bloqueado)

    def test_PU13_receta_con_nombre_duplicado(self):
        with self.assertRaises(IntegrityError):
            mk_receta("TF-6")

    def test_PU14_receta_con_tolerancias_invertidas(self):
        with self.assertRaises(Exception):
            Receta(nombre="X", espesor_mm=6, material="A", min_tol=60, max_tol=30).full_clean()
        with self.assertRaises(IntegrityError):                # CHECK en la base de datos
            Receta.objects.create(nombre="Y", espesor_mm=6, material="A", min_tol=60, max_tol=30)

    def test_PU15_usuario_con_username_vacio(self):
        f = UsuarioForm({"nombre_completo": "Ana", "username": "", "rol": Rol.objects.get(nombre="Operador").pk})
        self.assertFalse(f.is_valid())
        self.assertIn("username", f.errors)

    def test_PU16_usuario_sin_rol(self):
        self.assertFalse(UsuarioForm({"nombre_completo": "Ana", "username": "ana"}).is_valid())
        with self.assertRaises(IntegrityError):
            Usuario.objects.create(username="sinrol", nombre_completo="Sin rol")

    def test_PU17_tasa_de_aprobacion(self):
        for i, (ang, est) in enumerate([(12.5, "Aprobado")] * 4 + [(14.0, "Rechazado")]):
            mk_registro(self.lote, f"B{i}", ang, est)
        r = login("sup").get("/supervisor/")
        self.assertEqual(r.context["tasa_ap"], 80.0)

    def test_PU18_restablecer_contrasena_reinicia_bloqueo(self):
        self.op.intentos_fallidos, self.op.bloqueado_hasta = 3, timezone.now() + timedelta(minutes=10)
        self.op.save()
        login("adm").post(f"/administracion/usuarios/{self.op.pk}/", {"accion": "reset"})
        self.op.refresh_from_db()
        self.assertEqual((self.op.intentos_fallidos, self.op.bloqueado, self.op.cambio_obligatorio), (0, False, True))

    def test_PU19_turno_segun_hora(self):
        tz = timezone.get_current_timezone()
        self.assertEqual(Turno.para(timezone.make_aware(datetime(2026, 10, 19, 7, 0), tz)).nombre, "Mañana")
        self.assertEqual(Turno.para(timezone.make_aware(datetime(2026, 10, 19, 14, 0), tz)).nombre, "Tarde")
        self.assertEqual(Turno.para(timezone.make_aware(datetime(2026, 10, 19, 23, 30), tz)).nombre, "Noche")
        self.assertEqual(Turno.para(timezone.make_aware(datetime(2026, 10, 19, 5, 59), tz)).nombre, "Noche")

    def test_PU20_metricas_invalidas(self):
        for m in ("texto", [1, 2], {f"k{i}": i for i in range(60)}, {"x": "a" * 5000}):
            datos, error = validar_datos({"lote": "L1", "id_batch": "B", "angulo": 12, "metricas": m})
            self.assertIsNone(datos)
            self.assertTrue(error.startswith("metricas"))


# ============================================================ Integración y seguridad (Tabla 43)
class PruebasIntegracion(Base):
    def test_PI01_login_valido_redirige_segun_rol(self):
        c = Client()
        self.assertRedirects(c.post("/login/", {"username": "op", "password": CLAVE}), "/", fetch_redirect_response=False)
        self.assertRedirects(c.get("/"), "/operador/")

    def test_PI02_login_invalido_mensaje_generico(self):
        r = Client().post("/login/", {"username": "op", "password": "mala"})
        r2 = Client().post("/login/", {"username": "noexiste", "password": "mala"})
        self.assertContains(r, "Usuario o contraseña incorrectos")
        self.assertContains(r2, "Usuario o contraseña incorrectos")

    def test_PI03_ruta_protegida_sin_sesion(self):
        r = Client().get("/administracion/recetas/")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith("/login/"))

    def test_PI04_operador_intenta_crear_receta(self):
        r = login("op").post("/administracion/recetas/", {"nombre": "Z", "espesor_mm": 6, "material": "A", "min_tol": 1, "max_tol": 2})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(Receta.objects.filter(nombre="Z").exists())

    def test_PI05_operador_intenta_gestionar_lotes(self):
        self.assertEqual(login("op").post("/administracion/lotes/", {"codigo": "LX", "cantidad": 1}).status_code, 403)

    def test_PI06_administrador_crea_receta(self):
        r = login("adm").post("/administracion/recetas/", {"nombre": "TF-8", "espesor_mm": 8, "material": "SAE 1008",
                                                          "min_tol": 14, "max_tol": 15})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Receta.objects.filter(nombre="TF-8", activo=True).exists())

    def test_PI07_registrar_inspeccion_completa(self):
        r = self.api({"lote": "L1", "id_batch": "B1", "angulo": 12.5})
        self.assertEqual((r.status_code, r.json()["estado"]), (201, "Aprobado"))
        self.assertIsNotNone(RegistroInspeccion.objects.get().turno)

    def test_PI08_token_de_captura_invalido(self):
        self.assertEqual(self.api({"lote": "L1", "id_batch": "B1", "angulo": 12}, tok="falso").status_code, 401)
        self.assertEqual(self.api({"lote": "L1", "id_batch": "B1", "angulo": 12}, tok="").status_code, 401)
        self.assertTrue(Alarma.objects.filter(tipo="token_invalido", nivel="informativa").exists())
        self.assertEqual(RegistroInspeccion.objects.count(), 0)

    def test_PI09_angulo_fuera_de_rango(self):
        r = self.api({"lote": "L1", "id_batch": "B1", "angulo": 370})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(RegistroInspeccion.objects.count(), 0)

    def test_PI10_lote_inexistente(self):
        self.assertEqual(self.api({"lote": "X", "id_batch": "B1", "angulo": 12}).status_code, 404)
        self.assertTrue(Alarma.objects.filter(tipo="dato_invalido").exists())

    def test_PI11_batch_repetido(self):
        self.assertEqual(self.api({"lote": "L1", "id_batch": "B1", "angulo": 12}).status_code, 201)
        self.assertEqual(self.api({"lote": "L1", "id_batch": "B1", "angulo": 12}).status_code, 409)
        self.assertEqual(RegistroInspeccion.objects.count(), 1)

    def test_PI12_no_existen_lotes_sin_receta(self):
        r = login("adm").post("/administracion/lotes/", {"codigo": "L2", "cantidad": 100})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Lote.objects.filter(codigo="L2").exists())

    def test_PI13_inspeccion_rechazada_genera_alarma_critica(self):
        r = self.api({"lote": "L1", "id_batch": "B1", "angulo": 13.4})
        self.assertEqual((r.status_code, r.json()["estado"]), (201, "Rechazado"))
        self.assertTrue(Alarma.objects.filter(tipo="rechazado", nivel="critica").exists())
        self.assertEqual((RegistroInspeccion.objects.get().limite_min, RegistroInspeccion.objects.get().limite_max), (12, 13))

    def test_PI14_consultar_alarmas_por_nivel(self):
        self.api({"lote": "L1", "id_batch": "B1", "angulo": 14})
        self.api({"lote": "NO", "id_batch": "B2", "angulo": 12})
        r = login("op").get("/operador/alarmas/?nivel=critica")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(all(a.nivel == "critica" for a in r.context["alarmas"]))
        self.assertEqual(len(r.context["alarmas"]), 1)

    def test_PI15_trazar_por_lote(self):
        mk_registro(self.lote, "B1", 12.5)
        r = login("sup").get("/supervisor/lote/?q=L1")
        self.assertEqual((r.status_code, len(r.context["insp"])), (200, 1))

    def test_PI16_consultar_por_rango_de_fechas(self):
        mk_registro(self.lote, "B1", 12.5, fecha=timezone.now() - timedelta(days=10))
        mk_registro(self.lote, "B2", 12.5)
        hoy = timezone.localdate()
        r = login("op").get(f"/operador/historial/?desde={hoy - timedelta(days=1)}&hasta={hoy}")
        self.assertEqual(r.context["page"].paginator.count, 1)

    def test_PI17_rango_de_fechas_invertido(self):
        mk_registro(self.lote, "B1", 12.5)
        r = login("op").get("/operador/historial/?desde=2026-12-31&hasta=2026-01-01")
        self.assertContains(r, "rango de fechas es inválido")
        self.assertEqual(r.context["page"].paginator.count, 0)

    def test_PI18_operador_registra_observacion(self):
        reg = mk_registro(self.lote, "B1", 12.5)
        login("op").post(f"/inspeccion/{reg.pk}/", {"tipo": "nota", "descripcion": "Revisar matriz"})
        o = Observacion.objects.get()
        self.assertEqual((o.usuario, o.registro), (self.op, reg))

    def test_PI19_exportar_reporte_csv(self):
        mk_registro(self.lote, "B1", 12.5)
        r = login("sup").get("/supervisor/exportar/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("INS-", r.content.decode())

    def test_PI20_operador_intenta_exportar(self):
        self.assertEqual(login("op").get("/supervisor/exportar/").status_code, 403)

    def test_PI21_crear_lote_con_receta(self):
        login("adm").post("/administracion/lotes/", {"codigo": "L9", "receta": self.receta.pk, "cantidad": 100})
        self.assertEqual(Lote.objects.get(codigo="L9").receta, self.receta)

    def test_PI22_crear_lote_con_codigo_duplicado(self):
        r = login("adm").post("/administracion/lotes/", {"codigo": "L1", "receta": self.receta.pk, "cantidad": 1})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Lote.objects.filter(codigo="L1").count(), 1)

    def test_PI23_cerrar_lote_ya_cerrado(self):
        fin = timezone.now()
        self.lote.fecha_fin = fin
        self.lote.save()
        login("adm").post(f"/administracion/lotes/{self.lote.pk}/cerrar/")
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.fecha_fin, fin)

    def test_PI24_eliminar_lote_con_inspecciones(self):
        mk_registro(self.lote, "B1", 12.5)
        with self.assertRaises(ProtectedError):
            self.lote.delete()
        self.assertTrue(Lote.objects.filter(pk=self.lote.pk).exists())

    def test_PI25_mensaje_de_error_comprensible(self):
        r = self.api({"lote": "L1", "id_batch": "B1"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json(), {"error": "angulo: campo obligatorio"})

    def test_PI26_recuperacion_usuario_inexistente(self):
        mail.outbox.clear()
        r = Client().post("/recuperar/", {"email": "noexiste@aza.local"})
        self.assertContains(r, "Si el correo ingresado corresponde a una cuenta activa")
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(Alarma.objects.filter(tipo=Alarma.RECUPERACION).exists())

    def test_PI27_recuperacion_usuario_valido_via_correo(self):
        mail.outbox.clear()
        self.op.intentos_fallidos = 2
        self.op.bloqueado_hasta = timezone.now() + timedelta(minutes=10)
        self.op.save(update_fields=["intentos_fallidos", "bloqueado_hasta"])

        r = Client().post("/recuperar/", {"email": "op@aza.local"})
        self.assertContains(r, "Si el correo ingresado corresponde a una cuenta activa")
        # Ya NO se envía solicitud al Administrador
        self.assertFalse(Alarma.objects.filter(tipo=Alarma.RECUPERACION).exists())
        self.assertNotContains(login("adm").get("/administracion/usuarios/"), "Solicitudes de recuperación")
        # Sí se envía correo con enlace firmado de un solo uso
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["op@aza.local"])
        m = re.search(r"(/recuperar/confirmar/[^\s]+)", mail.outbox[0].body)
        self.assertIsNotNone(m)
        url_reset = m.group(1)

        c = Client()
        self.assertEqual(c.get(url_reset).status_code, 200)
        # Rechaza contraseña débil
        r_weak = c.post(url_reset, {"nueva": "debil", "confirmacion": "debil"})
        self.assertContains(r_weak, "Requisitos incumplidos")
        # Acepta contraseña conforme a política y desbloquea la cuenta
        nueva = "Recuperada#AZA2026"
        r_ok = c.post(url_reset, {"nueva": nueva, "confirmacion": nueva})
        self.assertRedirects(r_ok, "/login/", fetch_redirect_response=False)
        self.op.refresh_from_db()
        self.assertTrue(self.op.check_password(nueva))
        self.assertFalse(self.op.bloqueado)
        self.assertEqual(self.op.intentos_fallidos, 0)
        # Reutilizar el enlace ya consumido falla (400)
        self.assertEqual(c.get(url_reset).status_code, 400)

    def test_PI28_administrador_cambia_rol(self):
        sup = Rol.objects.get(nombre="Supervisor")
        login("adm").post(f"/administracion/usuarios/{self.op.pk}/", {"accion": "rol", "rol": sup.pk})
        self.op.refresh_from_db()
        self.assertEqual(self.op.rol, sup)

    def test_PI29_operador_intenta_modificar_usuario(self):
        self.assertEqual(login("op").post(f"/administracion/usuarios/{self.sup.pk}/", {"accion": "toggle"}).status_code, 403)

    def test_PI30_administrador_intenta_desactivarse(self):
        login("adm").post(f"/administracion/usuarios/{self.adm.pk}/", {"accion": "toggle"})
        self.adm.refresh_from_db()
        self.assertTrue(self.adm.is_active)

    def test_PI31_administrador_crea_token(self):
        r = login("adm").post("/administracion/tokens/", {"accion": "crear", "nombre": "Cámara línea 1"})
        claro = r.context["nuevo"]
        t = TokenApi.objects.get(nombre="Cámara línea 1")
        self.assertEqual(t.token_hash, TokenApi.hash(claro))
        self.assertNotEqual(t.token_hash, claro)

    def test_PI32_operador_intenta_crear_token(self):
        self.assertEqual(login("op").post("/administracion/tokens/", {"accion": "crear", "nombre": "x"}).status_code, 403)

    def test_PI33_administrador_revoca_token(self):
        t = TokenApi.objects.get(nombre="Simulador")
        login("adm").post(f"/administracion/tokens/{t.pk}/revocar/")
        self.assertEqual(self.api({"lote": "L1", "id_batch": "B1", "angulo": 12}).status_code, 401)

    def test_PI34_ingesta_con_metricas_json(self):
        m = {"scene": "oscura", "exit_confidence": "ALTA", "angle_confidence": "MEDIA", "circle_radius": 312.4}
        r = self.api({"lote": "L1", "id_batch": "Trigger_0001", "angulo": 12.4, "carpeta": "2026-10-19/Trigger_0001",
                      "metricas": m})
        self.assertEqual(r.status_code, 201)
        reg = RegistroInspeccion.objects.get()
        self.assertEqual(reg.metricas["circle_radius"], 312.4)
        self.assertEqual(RegistroInspeccion.objects.filter(metricas__angle_confidence="MEDIA").count(), 1)
        self.assertContains(login("op").get(f"/inspeccion/{reg.pk}/"), "Métricas del análisis")
        conf = dict(login("sup").get("/supervisor/").context["por_confianza"])
        self.assertEqual(conf.get("MEDIA"), 1)

    def test_PI35_codigo_lote_con_letra_receta_y_fecha(self):
        rec_b = mk_receta("TF-10", 16.0, 17.0, letra="B")
        login("adm").post("/administracion/lotes/", {"codigo": "", "receta": rec_b.pk, "cantidad": 500})
        hoy = timezone.localdate().strftime("%Y%m%d")
        self.assertTrue(Lote.objects.filter(codigo=f"B-{hoy}-01", receta=rec_b).exists())

    def test_PI36_operador_inicia_releva_y_termina_lote(self):
        op2 = mk_user("op2", "Operador")
        login("op").post(f"/operador/lote/{self.lote.pk}/", {"accion": "iniciar"})
        self.lote.refresh_from_db()
        self.assertEqual((self.lote.operador_inicio, self.lote.operador_activo), (self.op, self.op))
        self.assertEqual(self.api({"lote": "L1", "id_batch": "L1-B01", "angulo": 12.5}).status_code, 201)
        self.assertEqual(RegistroInspeccion.objects.get(id_batch="L1-B01").operador, self.op)

        login("op2").post(f"/operador/lote/{self.lote.pk}/", {"accion": "iniciar"})
        login("op2").post(f"/operador/lote/{self.lote.pk}/", {"accion": "terminar"})
        self.lote.refresh_from_db()
        self.assertEqual((self.lote.operador_inicio, self.lote.operador_fin), (self.op, op2))
        self.assertFalse(self.lote.abierto)

    def test_PI37_estadisticas_3_turnos_y_rendimiento_operadores(self):
        mk_registro(self.lote, "B-OP1-1", 12.4, "Aprobado", operador=self.op)
        mk_registro(self.lote, "B-OP1-2", 14.0, "Rechazado", operador=self.op)
        r = login("sup").get("/supervisor/")
        self.assertEqual(len(r.context["rendimiento_turnos"]), 3)
        ops = {x["username"]: x for x in r.context["rendimiento_operadores"]}
        self.assertEqual(ops["op"]["total"], 2)
        self.assertEqual(ops["op"]["tasa"], 50.0)

    def test_PI38_auditoria_registra_usuario_y_panel_admin(self):
        c = login("adm")
        c.post("/administracion/recetas/", {"codigo_letra": "Z", "nombre": "TF-Z", "espesor_mm": 5, "material": "SAE 1010",
                                             "min_tol": 10, "max_tol": 11})
        self.assertTrue(RegistroAuditoria.objects.filter(usuario=self.adm, modulo="Recetas", accion="Creación de receta").exists())
        r = c.get("/administracion/panel/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "TF-Z")

    def test_PI39_operador_no_accede_panel_auditoria(self):
        self.assertEqual(login("op").get("/administracion/panel/").status_code, 403)

    def test_PI40_crud_eliminacion_segura_receta_y_lote(self):
        # Operador recibe 403 al intentar eliminar
        self.assertEqual(login("op").post(f"/administracion/recetas/{self.receta.pk}/eliminar/").status_code, 403)
        self.assertEqual(login("op").post(f"/administracion/lotes/{self.lote.pk}/eliminar/").status_code, 403)

        adm = login("adm")
        # Receta sin lotes se elimina físicamente y deja auditoría
        r_tmp = Receta.objects.create(codigo_letra="Z", nombre="TF-TEMP", espesor_mm=8, material="SAE 1008", min_tol=10, max_tol=11)
        resp = adm.post(f"/administracion/recetas/{r_tmp.pk}/eliminar/", follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Receta.objects.filter(pk=r_tmp.pk).exists())
        self.assertTrue(RegistroAuditoria.objects.filter(modulo="Recetas", accion="Eliminación de receta").exists())

        # Lote sin inspecciones se elimina físicamente
        l_tmp = Lote.objects.create(codigo="A-20261121-99", receta=self.receta)
        resp = adm.post(f"/administracion/lotes/{l_tmp.pk}/eliminar/", follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Lote.objects.filter(pk=l_tmp.pk).exists())
        self.assertTrue(RegistroAuditoria.objects.filter(modulo="Lotes", accion="Eliminación de lote").exists())

        # Receta con lote y lote con inspección quedan protegidos (PROTECT)
        mk_registro(self.lote, "B-PROT", 12.5)
        adm.post(f"/administracion/recetas/{self.receta.pk}/eliminar/")
        adm.post(f"/administracion/lotes/{self.lote.pk}/eliminar/")
        self.assertTrue(Receta.objects.filter(pk=self.receta.pk).exists())
        self.assertTrue(Lote.objects.filter(pk=self.lote.pk).exists())

    def test_PI41_informe_de_gestion_supervisor_y_admin(self):
        self.api({"lote": "L1", "id_batch": "B-INF1", "angulo": 12.5})
        self.api({"lote": "L1", "id_batch": "B-INF2", "angulo": 14.2})
        # Operador no puede acceder al informe de gestión
        self.assertEqual(login("op").get("/supervisor/informe/").status_code, 403)
        # Supervisor y Administrador acceden y generan el informe con indicadores reales
        for u in ("sup", "adm"):
            r = login(u).get("/supervisor/informe/")
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, "Informe de Gestión Operacional y Calidad Angular")
            self.assertEqual(r.context["total"], 2)
            self.assertEqual(r.context["aprobados"], 1)
            self.assertEqual(r.context["rechazados"], 1)
            self.assertEqual(len(r.context["rendimiento_turnos"]), 3)
        self.assertTrue(RegistroAuditoria.objects.filter(modulo="Supervisión", accion="Generación de informe de gestión").exists())

    def test_PI42_filtro_con_obs_y_reconocimiento_alarma(self):
        r1 = mk_registro(self.lote, "B-OBS1", 12.5)
        mk_registro(self.lote, "B-OBS2", 12.6)
        op_user = Usuario.objects.get(username="op")
        Observacion.objects.create(registro=r1, usuario=op_user, tipo="nota", descripcion="Desgaste leve en hilera.")
        c_op = login("op")
        resp = c_op.get("/operador/historial/", {"con_obs": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'name="con_obs"')
        self.assertEqual(resp.context["page"].paginator.count, 1)
        self.assertEqual(resp.context["page"].object_list[0].pk, r1.pk)

        # Alarma crítica de proceso + reconocimiento solo por Operador
        self.api({"lote": "L1", "id_batch": "B-ALM", "angulo": 14.5})
        alarma = Alarma.de_proceso().get(nivel=Alarma.CRITICA)
        self.assertFalse(alarma.atendida)
        self.assertEqual(login("sup").post(f"/operador/alarmas/{alarma.pk}/atender/").status_code, 403)
        r_at = c_op.post(f"/operador/alarmas/{alarma.pk}/atender/", follow=True)
        self.assertEqual(r_at.status_code, 200)
        alarma.refresh_from_db()
        self.assertTrue(alarma.atendida)
        self.assertTrue(RegistroAuditoria.objects.filter(modulo="Alarmas", accion="Reconocimiento de alarma").exists())


class PruebasSeguridad(Base):
    def test_PS01_inyeccion_sql_en_filtro(self):
        mk_registro(self.lote, "B1", 12.5)
        r = login("op").get("/operador/historial/", {"lote": "1' OR '1'='1", "receta": "1 OR 1=1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["page"].paginator.count, 0)

    def test_PS02_sesion_expirada(self):
        c = login("op")
        s = c.session
        s.set_expiry(-1)
        s.save()
        r = c.get("/operador/")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith("/login/"))

    def test_PS03_token_de_captura_revocado(self):
        TokenApi.objects.update(activo=False)
        self.assertEqual(self.api({"lote": "L1", "id_batch": "B1", "angulo": 12}).status_code, 401)
        self.assertEqual(RegistroInspeccion.objects.count(), 0)

    def test_PS04_bloqueo_rechaza_tambien_login_valido(self):
        c = Client()
        for _ in range(5):
            c.post("/login/", {"username": "op", "password": "mala"})
        self.assertContains(c.post("/login/", {"username": "op", "password": CLAVE}), "bloqueado")

    def test_PS05_token_de_captura_no_abre_pantallas(self):
        r = Client().get("/operador/", HTTP_AUTHORIZATION=f"Bearer {self.tok}")
        self.assertEqual(r.status_code, 302)

    def test_PS06_csrf_en_formularios(self):
        c = Client(enforce_csrf_checks=True)
        self.assertEqual(c.post("/login/", {"username": "op", "password": CLAVE}).status_code, 403)

    def test_PS07_xss_en_observaciones(self):
        reg = mk_registro(self.lote, "B1", 12.5)
        c = login("op")
        c.post(f"/inspeccion/{reg.pk}/", {"tipo": "nota", "descripcion": "<script>alert(1)</script>"})
        html = c.get(f"/inspeccion/{reg.pk}/").content.decode()
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_PS08_inyeccion_de_formulas_en_csv(self):
        l2 = Lote.objects.create(codigo="=HYPERLINK(1)", receta=self.receta)
        mk_registro(l2, "B1", 12.5)
        self.assertIn("'=HYPERLINK(1)", login("sup").get("/supervisor/exportar/").content.decode())

    def test_PS09_cabeceras_de_seguridad(self):
        r = Client().get("/login/")
        self.assertEqual(r["X-Frame-Options"], "DENY")
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")

    def test_PS10_registro_de_eventos_sin_contrasenas(self):
        with self.assertLogs("aza.seguridad", level="WARNING") as cm:
            Client().post("/login/", {"username": "op", "password": "MiClaveSecreta#1"})
        self.assertTrue(any("login fallido" in m for m in cm.output))
        self.assertFalse(any("MiClaveSecreta" in m for m in cm.output))

    def test_PS11_limite_de_peticiones_api(self):
        with self.settings(API_LIMITE_POR_MINUTO=3):
            codigos = [self.api({"lote": "L1", "id_batch": f"B{i}", "angulo": 12}).status_code for i in range(4)]
        self.assertEqual(codigos[-1], 429)

    def test_PS12_rate_limit_usa_x_forwarded_for(self):
        c1 = Client()
        post_xff = lambda xff, b: c1.post(
            "/api/inspecciones",
            json.dumps({"lote": "L1", "id_batch": b, "angulo": 12.5}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tok}",
            HTTP_X_FORWARDED_FOR=xff,
        )
        # 1) Sin proxy confiable (TRUSTED_PROXY_HOPS=0): rotar X-Forwarded-For NO evade el límite 429
        cache.clear()
        with self.settings(API_LIMITE_POR_MINUTO=2, TRUSTED_PROXY_HOPS=0):
            self.assertEqual(post_xff("198.51.100.1", "BZ1").status_code, 201)
            self.assertEqual(post_xff("198.51.100.2", "BZ2").status_code, 201)
            self.assertEqual(post_xff("198.51.100.3", "BZ3").status_code, 429)

        # 2) Tras 1 proxy confiable (TRUSTED_PROXY_HOPS=1, ej. Render): toma parts[-1] (IP real agregada por el proxy)
        # Un atacante que cambia el valor izquierdo sigue bloqueado (429), pero otro cliente real sí pasa (201)
        cache.clear()
        with self.settings(API_LIMITE_POR_MINUTO=2, TRUSTED_PROXY_HOPS=1):
            self.assertEqual(post_xff("198.51.100.1, 203.0.113.10", "BX1").status_code, 201)
            self.assertEqual(post_xff("198.51.100.2, 203.0.113.10", "BX2").status_code, 201)
            self.assertEqual(post_xff("198.51.100.3, 203.0.113.10", "BX3").status_code, 429)
            self.assertEqual(post_xff("198.51.100.1, 203.0.113.11", "BX4").status_code, 201)


# ============================================================ Funcionales sin navegador (Tabla 44)
class PruebasFuncionales(Base):
    def test_PF03_gestion_de_receta_conserva_historico(self):
        self.api({"lote": "L1", "id_batch": "B1", "angulo": 12.9})
        login("adm").post(f"/administracion/recetas/{self.receta.pk}/", {
            "nombre": "TF-6", "espesor_mm": 6, "material": "SAE 1008", "min_tol": 12.0, "max_tol": 12.5})
        self.receta.refresh_from_db()
        self.assertEqual(self.receta.max_tol, 12.5)
        self.assertEqual(RegistroInspeccion.objects.get().limite_max, 13.0)   # el histórico no cambia

    def test_PF04_cambio_de_contrasena_obligatorio(self):
        mk_user("nuevo", "Operador", "Temporal#2026x", cambio=True)
        c = login("nuevo", "Temporal#2026x")
        self.assertRedirects(c.get("/operador/"), "/cambiar-password/", fetch_redirect_response=False)
        c.post("/cambiar-password/", {"temporal": "Temporal#2026x", "nueva": "Nueva#Clave2026", "confirmacion": "Nueva#Clave2026"})
        self.assertEqual(c.get("/operador/").status_code, 200)

    def test_PF07_cierre_de_sesion_por_inactividad(self):
        self.assertEqual(settings.SESSION_COOKIE_AGE, 30 * 60)
        self.assertTrue(settings.SESSION_SAVE_EVERY_REQUEST)    # el plazo se renueva con cada actividad

    def test_PI43_admin_modifica_limite_intentos_fallidos(self):
        adm = login("adm")
        # Rechaza valores fuera de rango seguro (ej. 1 intento)
        r_bad = adm.post("/administracion/usuarios/", {"accion": "seguridad", "max_intentos_fallidos": 1, "minutos_bloqueo": 15})
        self.assertEqual(r_bad.status_code, 200)
        self.assertEqual(ConfiguracionSeguridad.actual().max_intentos_fallidos, 5)
        # Actualiza límite a 3 intentos y 20 min de bloqueo
        r_ok = adm.post("/administracion/usuarios/", {"accion": "seguridad", "max_intentos_fallidos": 3, "minutos_bloqueo": 20})
        self.assertRedirects(r_ok, "/administracion/usuarios/", fetch_redirect_response=False)
        cfg = ConfiguracionSeguridad.actual()
        self.assertEqual((cfg.max_intentos_fallidos, cfg.minutos_bloqueo, cfg.actualizado_por), (3, 20, self.adm))
        self.assertTrue(RegistroAuditoria.objects.filter(modulo="Seguridad", accion="Política de bloqueo actualizada").exists())
        # Verifica que el bloqueo ahora se dispara al 3.er intento fallido
        c = Client()
        for _ in range(3):
            c.post("/login/", {"username": "op", "password": "incorrecta"})
        self.op.refresh_from_db()
        self.assertTrue(self.op.bloqueado)

    def test_PI44_admin_crea_y_actualiza_correo_usuario(self):
        adm = login("adm")
        rol_op = Rol.objects.get(nombre="Operador")
        r = adm.post("/administracion/usuarios/", {
            "accion": "crear",
            "nombre_completo": "Operador Nuevo",
            "username": "op_correo",
            "email": "op_correo@aza.cl",
            "rol": rol_op.pk,
        })
        self.assertEqual(r.status_code, 200)
        nuevo = Usuario.objects.get(username="op_correo")
        self.assertEqual(nuevo.email, "op_correo@aza.cl")
        # Actualizar correo inline
        adm.post(f"/administracion/usuarios/{nuevo.pk}/", {"accion": "email", "email": "nuevo_mail@aza.cl"})
        nuevo.refresh_from_db()
        self.assertEqual(nuevo.email, "nuevo_mail@aza.cl")

    def test_PI45_grafico_eficiencia_usuarios(self):
        op2 = mk_user("op2", "Operador")
        mk_registro(self.lote, "EF1", 12.5, "Aprobado", operador=self.op)
        mk_registro(self.lote, "EF2", 12.6, "Aprobado", operador=self.op)
        mk_registro(self.lote, "EF3", 12.4, "Aprobado", operador=op2)
        mk_registro(self.lote, "EF4", 14.5, "Rechazado", operador=op2)

        r_sup = login("sup").get("/supervisor/")
        self.assertContains(r_sup, 'id="chart-eficiencia-ops"')
        ch = r_sup.context["chart_operadores"]
        self.assertTrue(ch["con_datos"])
        tasas = dict(zip(ch["usernames"], ch["tasa"]))
        self.assertEqual(tasas["op"], 100.0)
        self.assertEqual(tasas["op2"], 50.0)

        r_inf = login("sup").get("/supervisor/informe/")
        self.assertContains(r_inf, 'id="chart-eficiencia-ops"')

        r_adm = login("adm").get("/administracion/panel/")
        self.assertContains(r_adm, 'id="chart-eficiencia-ops"')

    def test_PI46_rango_360_y_guia_operativa_y_overlay_hough(self):
        rec360 = mk_receta(nombre="TF-360", lo=220.0, hi=250.0, letra="D")
        Lote.objects.create(codigo="L360", receta=rec360, operador_inicio=self.op, operador_activo=self.op)
        # 239.4° (valor real de captura planta) → Aprobado / Mantener ritmo
        r1 = self.api({"lote": "L360", "id_batch": "B360-1", "angulo": 239.4})
        self.assertEqual((r1.status_code, r1.json()["estado"], r1.json()["guia"]), (201, "Aprobado", "MANTENER RITMO"))
        # Bajo mínimo → Adelantar siguiente batch
        r2 = self.api({"lote": "L360", "id_batch": "B360-2", "angulo": 215.0})
        self.assertEqual((r2.status_code, r2.json()["estado"], r2.json()["guia"]), (201, "Rechazado", "ADELANTAR SIGUIENTE BATCH"))
        # Sobre máximo → Retrasar siguiente batch
        r3 = self.api({"lote": "L360", "id_batch": "B360-3", "angulo": 255.0})
        self.assertEqual((r3.status_code, r3.json()["estado"], r3.json()["guia"]), (201, "Rechazado", "RETRASAR SIGUIENTE BATCH"))
        # Polling JSON incluye guía y detalle incluye overlay Hough
        op_c = login("op")
        u_json = op_c.get("/operador/ultima.json").json()
        self.assertEqual(u_json["ultima"]["guia"]["accion"], "RETRASAR SIGUIENTE BATCH")
        det = op_c.get(f"/inspeccion/{r3.json()['id']}/")
        self.assertContains(det, 'id="frame-overlay-svg"')
        self.assertContains(det, "RETRASAR SIGUIENTE BATCH")

    def test_PI47_alarma_deriva_tres_rechazos_consecutivos(self):
        r1 = self.api({"lote": "L1", "id_batch": "DR1", "angulo": 14.1})
        r2 = self.api({"lote": "L1", "id_batch": "DR2", "angulo": 14.3})
        self.assertFalse(r1.json()["deriva"])
        self.assertFalse(r2.json()["deriva"])
        self.assertFalse(Alarma.objects.filter(tipo=Alarma.DERIVA).exists())
        r3 = self.api({"lote": "L1", "id_batch": "DR3", "angulo": 14.5})
        self.assertTrue(r3.json()["deriva"])
        self.assertTrue(Alarma.objects.filter(tipo=Alarma.DERIVA, nivel=Alarma.CRITICA, lote=self.lote).exists())

    def test_PI48_estadistica_proceso_sigma_cp_cpk(self):
        for i, ang in enumerate([12.40, 12.50, 12.55, 12.48, 12.52]):
            mk_registro(self.lote, f"SPC-{i}", ang, "Aprobado", operador=self.op)
        sup = login("sup")
        r_dash = sup.get("/supervisor/")
        est = r_dash.context["estadistica"]
        self.assertIsNotNone(est["sigma"])
        self.assertGreater(est["cp"], 1.33)
        self.assertGreater(est["cpk"], 1.33)
        self.assertEqual(est["clase"], "ok")
        self.assertContains(r_dash, "Control estadístico de proceso")
        r_inf = sup.get("/supervisor/informe/")
        self.assertContains(r_inf, "Indicadores de capacidad estadística")

    def test_PI49_health_check_y_respaldo_json(self):
        rh = Client().get("/health/")
        self.assertEqual(rh.status_code, 200)
        hd = rh.json()
        self.assertEqual((hd["status"], hd["database"]), ("ok", "ok"))
        self.assertIsInstance(hd["db_latency_ms"], float)
        # Solo Administrador puede descargar respaldo
        self.assertEqual(login("op").get("/administracion/respaldo/").status_code, 403)
        rb = login("adm").get("/administracion/respaldo/")
        self.assertEqual(rb.status_code, 200)
        self.assertIn("respaldo_aza_", rb["Content-Disposition"])
        bdata = json.loads(rb.content.decode())
        self.assertIn("recetas", bdata)
        self.assertIn("politica_seguridad", bdata)
        self.assertNotIn("password", rb.content.decode())
        self.assertNotIn("token_hash", rb.content.decode())

    def test_PI50_carga_rafaga_web_rapida_y_archivo(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.assertEqual(login("op").post("/administracion/lotes/cargar-rafaga/", {"modo": "rapida"}).status_code, 403)
        adm = login("adm")
        # Simulación rápida (3 lecturas centradas en 12.5°)
        r_rap = adm.post("/administracion/lotes/cargar-rafaga/", {
            "modo": "rapida", "lote_codigo": "L1", "cantidad": "3", "centro": "12.5", "dispersion": "0.1",
        })
        self.assertRedirects(r_rap, "/administracion/lotes/", fetch_redirect_response=False)
        self.assertEqual(RegistroInspeccion.objects.filter(lote=self.lote).count(), 3)
        # Importación desde archivo CSV (2 lecturas válidas)
        csv_bytes = b"lote,id_batch,angulo,carpeta\nL1,CSV-01,12.4,RESULTADOS/csv1\nL1,CSV-02,14.8,RESULTADOS/csv2\n"
        f_csv = SimpleUploadedFile("rafaga.csv", csv_bytes, content_type="text/csv")
        r_csv = adm.post("/administracion/lotes/cargar-rafaga/", {"modo": "archivo", "archivo": f_csv})
        self.assertRedirects(r_csv, "/administracion/lotes/", fetch_redirect_response=False)
        self.assertEqual(RegistroInspeccion.objects.filter(lote=self.lote).count(), 5)

    def test_PI51_pie_pagina_version_autoria_y_acerca_de(self):
        r_login = Client().get("/login/")
        self.assertContains(r_login, f"v{settings.APP_VERSION}")
        self.assertContains(r_login, settings.APP_AUTORES)
        r_about = Client().get("/acerca-de/")
        self.assertEqual(r_about.status_code, 200)
        self.assertContains(r_about, settings.APP_AUTORES)
        self.assertContains(r_about, "Robotic Systems Chile")

    def test_PI52_visualizacion_dual_y_receta_rendimiento_ideal(self):
        # Ángulo ideal fuera de ventana falla validación
        with self.assertRaises(Exception):
            Receta(codigo_letra="E", nombre="MalaIdeal", espesor_mm=6, material="SAE 1008",
                   rendimiento_km=7.0, angulo_ideal=20.0, min_tol=12.0, max_tol=13.0).full_clean()
        adm = login("adm")
        adm.post("/administracion/recetas/", {
            "codigo_letra": "E", "nombre": "TF-5.5 mm", "espesor_mm": 5.5, "material": "SAE 1008",
            "rendimiento_km": 8.0, "angulo_ideal": 12.4, "min_tol": 12.0, "max_tol": 13.0,
        })
        rec = Receta.objects.get(nombre="TF-5.5 mm")
        self.assertEqual((rec.rendimiento_km, rec.angulo_ideal), (8.0, 12.4))
        Lote.objects.create(codigo="LE1", receta=rec, operador_inicio=self.op, operador_activo=self.op)
        self.api({"lote": "LE1", "id_batch": "BE-1", "angulo": 12.4})
        op_c = login("op")
        r_live = op_c.get("/operador/")
        self.assertContains(r_live, 'id="live-frame-svg"')
        self.assertContains(r_live, 'id="gauge-svg"')
        self.assertContains(r_live, "8,0 km")
        u_json = op_c.get("/operador/ultima.json").json()["ultima"]
        self.assertEqual((u_json["rendimiento_km"], u_json["angulo_ideal"]), (8.0, 12.4))

    def test_PI53_supervisor_desbloquea_operador_y_recibe_alertas_seguridad(self):
        c = Client()
        for _ in range(5):
            c.post("/login/", {"username": "op", "password": "wrong"})
        self.op.refresh_from_db()
        self.assertTrue(self.op.bloqueado)
        # Se generó alerta de seguridad para Supervisor (y NO visible en alarmas de Operador)
        self.assertTrue(Alarma.de_seguridad().filter(usuario=self.op, nivel=Alarma.CRITICA, atendida=False).exists())
        sup = login("sup")
        self.assertGreaterEqual(sup.get("/supervisor/alertas-seguridad.json").json()["count"], 1)
        self.assertContains(sup.get("/supervisor/"), "Alertas de seguridad")
        # Supervisor no puede habilitar a un Administrador (403)
        self.assertEqual(sup.post(f"/supervisor/operadores/{self.adm.pk}/habilitar/").status_code, 403)
        # Supervisor desbloquea rápidamente al Operador
        r_hab = sup.post(f"/supervisor/operadores/{self.op.pk}/habilitar/", {"next": "sup_operadores"})
        self.assertRedirects(r_hab, "/supervisor/operadores/", fetch_redirect_response=False)
        self.op.refresh_from_db()
        self.assertFalse(self.op.bloqueado)
        self.assertFalse(Alarma.de_seguridad().filter(usuario=self.op, atendida=False).exists())
        # Operador ya puede iniciar sesión nuevamente
        self.assertRedirects(c.post("/login/", {"username": "op", "password": CLAVE}), "/", fetch_redirect_response=False)

    def test_PI54_captcha_offline_login(self):
        with self.settings(CAPTCHA_ENABLED=True):
            c = Client()
            r_get = c.get("/login/")
            self.assertContains(r_get, 'id="id-captcha"')
            ans = c.session.get("login_captcha_ans")
            self.assertTrue(ans and ans.isdigit())
            # Respuesta incorrecta rechaza login
            r_bad = c.post("/login/", {"username": "op", "password": CLAVE, "captcha": "999"})
            self.assertContains(r_bad, "Verificación CAPTCHA incorrecta")
            # Refrescar vía endpoint SVG genera nueva respuesta
            r_svg = c.get("/login/captcha.svg")
            self.assertEqual(r_svg.status_code, 200)
            self.assertIn("image/svg+xml", r_svg["Content-Type"])
            ans2 = c.session.get("login_captcha_ans")
            # Respuesta correcta permite ingreso
            r_ok = c.post("/login/", {"username": "op", "password": CLAVE, "captcha": ans2})
            self.assertRedirects(r_ok, "/", fetch_redirect_response=False)

    def test_PI55_login_rate_limit_y_tabla_parametrica(self):
        adm = login("adm")
        adm.post("/administracion/usuarios/", {
            "accion": "seguridad", "max_intentos_fallidos": 5, "minutos_bloqueo": 10,
            "login_rate_limit": 5, "captcha_activo": "",
        })
        cfg = ConfiguracionSeguridad.actual()
        self.assertEqual((cfg.login_rate_limit, cfg.captcha_activo), (5, False))
        cache.clear()
        c = Client()
        codes = [c.post("/login/", {"username": "noexiste", "password": "x"}).status_code for _ in range(6)]
        self.assertEqual(codes[-1], 429)
        self.assertTrue(Alarma.de_seguridad().filter(nivel=Alarma.CRITICA, descripcion__icontains="fuerza bruta").exists())

    def test_PI56_columna_operador_en_alarmas_informe(self):
        self.lote.operador_activo = self.op
        self.lote.save(update_fields=["operador_activo"])
        self.api({"lote": "L1", "id_batch": "INF-RECH-1", "angulo": 14.9})
        r = login("sup").get("/supervisor/informe/")
        self.assertContains(r, '<th scope="col">Operador</th>')
        self.assertContains(r, self.op.nombre_completo)

    def test_PI57_admin_aprueba_rechaza_inspeccion_con_auditoria(self):
        r_api = self.api({"lote": "L1", "id_batch": "DEC-1", "angulo": 14.8})
        pk = r_api.json()["id"]
        # Operador y Supervisor no pueden reclasificar (403)
        self.assertEqual(login("op").post(f"/inspeccion/{pk}/decision/", {"decision": "Aprobado", "justificacion": "Motivo válido largo"}).status_code, 403)
        self.assertEqual(login("sup").post(f"/inspeccion/{pk}/decision/", {"decision": "Aprobado", "justificacion": "Motivo válido largo"}).status_code, 403)
        adm = login("adm")
        # Admin sí puede ver el detalle
        self.assertEqual(adm.get(f"/inspeccion/{pk}/").status_code, 200)
        # Justificación muy corta se rechaza
        adm.post(f"/inspeccion/{pk}/decision/", {"decision": "Aprobado", "justificacion": "corto"})
        self.assertEqual(RegistroInspeccion.objects.get(pk=pk).estado.nombre, "Rechazado")
        # Decisión válida aprueba, preserva estado_original y ángulo, y registra auditoría + observación
        motivo = "Medición verificada con calibrador patrón en línea sin desviación real."
        adm.post(f"/inspeccion/{pk}/decision/", {"decision": "Aprobado", "justificacion": motivo})
        reg = RegistroInspeccion.objects.select_related("estado", "estado_original", "revisado_por").get(pk=pk)
        self.assertEqual((reg.estado.nombre, reg.estado_original.nombre, reg.revisado_por, reg.angulo),
                         ("Aprobado", "Rechazado", self.adm, 14.8))
        self.assertEqual(reg.justificacion_revision, motivo)
        self.assertTrue(reg.observaciones.filter(tipo="correccion", usuario=self.adm).exists())
        self.assertTrue(RegistroAuditoria.objects.filter(modulo="Inspecciones", accion="Decisión administrativa (Aprobado)").exists())

    def test_PI58_expiracion_y_rotacion_tokens_api(self):
        tok_obj, claro = TokenApi.crear("Estación Rotable", self.adm, dias_vigencia=30)
        self.assertTrue(tok_obj.vigente)
        self.assertGreaterEqual(tok_obj.dias_restantes, 29)
        # Simular vencimiento -> API rechaza 401
        tok_obj.fecha_expiracion = timezone.now() - timedelta(hours=1)
        tok_obj.save(update_fields=["fecha_expiracion"])
        self.assertTrue(tok_obj.expirado)
        r_exp = self.api({"lote": "L1", "id_batch": "EXP-1", "angulo": 12.5}, tok=claro)
        self.assertEqual(r_exp.status_code, 401)
        # Rotación atómica por Administrador
        adm = login("adm")
        r_rot = adm.post(f"/administracion/tokens/{tok_obj.pk}/rotar/", {"dias_vigencia": "60"})
        self.assertRedirects(r_rot, "/administracion/tokens/", fetch_redirect_response=False)
        r_tok_page = adm.get("/administracion/tokens/")
        nuevo_claro = r_tok_page.context["nuevo"]
        self.assertTrue(nuevo_claro and nuevo_claro != claro)
        tok_obj.refresh_from_db()
        self.assertFalse(tok_obj.activo)
        self.assertEqual(self.api({"lote": "L1", "id_batch": "ROT-1", "angulo": 12.5}, tok=nuevo_claro).status_code, 201)
        self.assertTrue(RegistroAuditoria.objects.filter(modulo="Tokens API", accion="Rotación de token").exists())

    def test_PI59_simulador_store_and_forward_cola_local(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import simulador

        with tempfile.TemporaryDirectory() as td:
            cola = simulador.ColaLocal(str(Path(td) / "cola.db"))
            p1 = simulador.construir_payload("L1", 1, 12.5)
            p2 = simulador.construir_payload("L1", 2, 12.6)
            cola.encolar(p1)
            cola.encolar(p2)
            self.assertEqual(cola.contar(), 2)
            # Corte persistente: no borra la cola
            with patch.object(simulador, "enviar_uno", return_value=(None, "Connection refused")):
                env, rest = simulador.drenar_cola("http://127.0.0.1:8000", "tok", cola)
                self.assertEqual((env, rest), (0, 2))
            # Reconexión (201 + 409 idempotente): drena todo
            with patch.object(simulador, "enviar_uno", side_effect=[(201, '{"id":1}'), (409, '{"error":"dup"}')]):
                env, rest = simulador.drenar_cola("http://127.0.0.1:8000", "tok", cola)
                self.assertEqual((env, rest), (2, 0))

    def test_PI60_concurrencia_codigos_lote_sin_duplicados(self):
        from unittest.mock import patch
        l_base = Lote.crear_con_codigo_seguro(self.receta)
        # Simula colisión concurrente devolviendo el código ya ocupado en el 1.er intento
        real_gen = Lote.generar_codigo
        llamadas = {"n": 0}

        def gen_con_colision(rec, fecha=None):
            llamadas["n"] += 1
            return l_base.codigo if llamadas["n"] == 1 else real_gen(rec, fecha=fecha)

        with patch.object(Lote, "generar_codigo", side_effect=gen_con_colision):
            l_sig = Lote.crear_con_codigo_seguro(self.receta)
        self.assertNotEqual(l_base.codigo, l_sig.codigo)
        self.assertEqual(llamadas["n"], 2)

    def test_PI61_ciclo_respaldo_y_restauracion_verificada(self):
        import io
        import tempfile
        from pathlib import Path
        from django.core.management import call_command

        adm = login("adm")
        adm.post("/administracion/usuarios/", {
            "accion": "seguridad", "max_intentos_fallidos": 4, "minutos_bloqueo": 25,
            "login_rate_limit": 15, "captcha_activo": "on",
        })
        r_api = self.api({"lote": "L1", "id_batch": "BK-01", "angulo": 14.5})
        pk = r_api.json()["id"]
        adm.post(f"/inspeccion/{pk}/decision/", {"decision": "Aprobado", "justificacion": "Revisión validada para respaldo."})
        raw_backup = adm.get("/administracion/respaldo/").content

        with tempfile.TemporaryDirectory() as td:
            bfile = Path(td) / "respaldo.json"
            bfile.write_bytes(raw_backup)
            out = io.StringIO()
            call_command("restaurar_respaldo", str(bfile), "--dry-run", stdout=out)
            self.assertIn("DRY-RUN OK", out.getvalue())

            # Borrar registros operacionales y alterar política
            Alarma.objects.all().delete()
            Observacion.objects.all().delete()
            RegistroInspeccion.objects.all().delete()
            Lote.objects.all().delete()
            cfg = ConfiguracionSeguridad.actual()
            cfg.max_intentos_fallidos = 9
            cfg.save()

            out2 = io.StringIO()
            call_command("restaurar_respaldo", str(bfile), stdout=out2)
            self.assertIn("Restauración completada", out2.getvalue())
            self.assertEqual(ConfiguracionSeguridad.actual().max_intentos_fallidos, 4)
            restored = RegistroInspeccion.objects.select_related("estado", "estado_original").get(id_batch="BK-01")
            self.assertEqual((restored.estado.nombre, restored.estado_original.nombre), ("Aprobado", "Rechazado"))
            self.assertTrue(restored.observaciones.exists())

    def test_PI62_seed_demo_volumen_configurable(self):
        import io
        from django.core.management import call_command
        out = io.StringIO()
        call_command("seed_demo", "--cantidad", "60", stdout=out)
        self.assertGreaterEqual(RegistroInspeccion.objects.count(), 60)
        self.assertEqual(Receta.objects.get(nombre="TF-6 mm").rendimiento_km, 8.0)

    def test_PI63_tls_verify_full_y_panel_inspecciones_admin(self):
        import os
        from unittest.mock import patch
        from aza.settings import _pg_options

        with patch.dict(os.environ, {"DB_SSLMODE": "verify-full", "DB_SSLROOTCERT": "/etc/ssl/supabase-ca.crt"}):
            opts = _pg_options()
        self.assertEqual(opts, {"sslmode": "verify-full", "sslrootcert": "/etc/ssl/supabase-ca.crt"})
        mk_registro(self.lote, "PNL-1", 12.5)
        r = login("adm").get("/administracion/panel/")
        self.assertContains(r, "Revisar / Decidir")

    def test_PI64_resend_email_backend_https(self):
        import json as _json
        from unittest.mock import MagicMock, patch
        from django.core.mail import EmailMessage
        from cuentas.mail_backend import ResendEmailBackend

        fake_resp = MagicMock(status=200)
        fake_resp.read.return_value = b'{"id": "re_demo_123"}'
        fake_conn = MagicMock()
        fake_conn.getresponse.return_value = fake_resp

        with self.settings(RESEND_API_KEY="re_test_key", RESEND_FROM_EMAIL="AZA <onboarding@resend.dev>"):
            with patch("cuentas.mail_backend.http.client.HTTPSConnection", return_value=fake_conn):
                backend = ResendEmailBackend()
                n = backend.send_messages([
                    EmailMessage("Prueba", "Enlace https://ejemplo/reset", "x@aza.local", ["op@gmail.com"])
                ])
        self.assertEqual(n, 1)
        args, kwargs = fake_conn.request.call_args
        self.assertEqual(args[:2], ("POST", "/emails"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer re_test_key")
        body = _json.loads(kwargs["body"].decode("utf-8"))
        self.assertEqual(body["from"], "AZA <onboarding@resend.dev>")
        self.assertEqual(body["to"], ["op@gmail.com"])
        fake_conn.close.assert_called_once()
