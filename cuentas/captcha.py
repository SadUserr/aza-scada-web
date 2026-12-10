"""CAPTCHA visual SVG 100 % offline (sin servicios externos) para proteger /login/ contra bots."""
import secrets

SESSION_KEY = "login_captcha_ans"


def _generar_svg(texto: str) -> str:
    """Genera un SVG nítido con líneas suaves de interferencia y ángulos leves."""
    chars = []
    x = 16
    for ch in texto:
        rot = secrets.randbelow(17) - 8       # -8° a +8°
        dy = secrets.randbelow(7) - 3
        color = "#f8fafc" if ch != "?" else "#f87171"
        chars.append(
            f'<text x="{x}" y="{29 + dy}" fill="{color}" font-family="monospace" '
            f'font-size="21" font-weight="800" transform="rotate({rot} {x} 26)">{ch}</text>'
        )
        x += 17 if ch != " " else 9

    lineas = []
    for _ in range(4):
        x1, y1 = secrets.randbelow(45), secrets.randbelow(42)
        x2, y2 = 120 + secrets.randbelow(55), secrets.randbelow(42)
        lineas.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="#475569" stroke-width="1.2" opacity="0.65"/>'
        )
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 44" width="180" height="44" '
        'role="img" aria-label="Desafío de verificación matemática">'
        '<rect width="180" height="44" rx="6" fill="#0f172a" stroke="#334155"/>'
        + "".join(lineas)
        + "".join(chars)
        + "</svg>"
    )


def generar_captcha(request) -> str:
    """Crea un desafío aritmético de un solo uso en sesión y devuelve el SVG."""
    a = 3 + secrets.randbelow(14)      # 3..16
    b = 2 + secrets.randbelow(9)       # 2..10
    request.session[SESSION_KEY] = str(a + b)
    return _generar_svg(f"{a} + {b} = ?")


def validar_captcha(request, respuesta: str) -> bool:
    """Valida y consume inmediatamente el CAPTCHA de la sesión (anti-reuso)."""
    esperada = request.session.pop(SESSION_KEY, None)
    if not esperada or not respuesta:
        return False
    return secrets.compare_digest(str(esperada).strip(), str(respuesta).strip())
