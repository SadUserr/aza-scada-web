"""Variables globales de versión y autoría inyectadas en todas las plantillas (pie de página y Acerca de)."""
from django.conf import settings


def app_info(request):
    return {
        "APP_VERSION": getattr(settings, "APP_VERSION", "2.1.0"),
        "APP_AUTORES": getattr(settings, "APP_AUTORES", "Benjamín Hernán González Soto · Martín Ignacio Rivera Cuevas"),
        "APP_ANIO": "2026",
    }
