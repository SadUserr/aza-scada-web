"""Backend de correo HTTPS mediante la API REST de Resend (puerto 443).
Permite enviar correos transaccionales reales desde despliegues en nube donde los puertos
SMTP salientes (25/465/587) están bloqueados, sin agregar dependencias externas."""
import http.client
import json
import ssl

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend


def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class ResendEmailBackend(BaseEmailBackend):
    """Envía mensajes de Django usando POST https://api.resend.com/emails."""

    API_HOST = "api.resend.com"
    API_PATH = "/emails"

    def send_messages(self, email_messages):
        api_key = getattr(settings, "RESEND_API_KEY", "").strip()
        if not api_key:
            if not self.fail_silently:
                raise RuntimeError("RESEND_API_KEY no está configurada.")
            return 0

        from_addr = (
            getattr(settings, "RESEND_FROM_EMAIL", "").strip()
            or "Aceros AZA SCADA <onboarding@resend.dev>"
        )
        timeout = int(getattr(settings, "EMAIL_TIMEOUT", 10))
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": f"aza-scada-web/{getattr(settings, 'APP_VERSION', '2.2.0')}",
        }

        enviados = 0
        for msg in email_messages:
            destinatarios = list(msg.to or [])
            if not destinatarios:
                continue
            payload = json.dumps({
                "from": from_addr,
                "to": destinatarios,
                "subject": msg.subject or "",
                "text": msg.body or "",
            }).encode("utf-8")

            conn = http.client.HTTPSConnection(self.API_HOST, timeout=timeout, context=_ssl_context())
            try:
                conn.request("POST", self.API_PATH, body=payload, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                if resp.status >= 300:
                    raise RuntimeError(f"Resend HTTP {resp.status}: {raw[:300]}")
                enviados += 1
            except Exception:
                if not self.fail_silently:
                    raise
            finally:
                conn.close()
        return enviados
