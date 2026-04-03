# Programador: Oscar Amaya Romero
"""Genera código QR para consulta DTE en el portal del MH de El Salvador."""

from __future__ import annotations

import base64
import io

try:
    import qrcode
    QR_DISPONIBLE = True
except ImportError:
    QR_DISPONIBLE = False

URL_CONSULTA_MH = "https://portaldgii.mh.gob.sv/ssc/consulta/fe?codigoGeneracion={}"


def generar_qr_dte_base64(codigo_generacion: str, tamano: int = 4, borde: int = 1) -> str | None:
    """
    Genera un QR que apunta a la consulta del DTE en el MH.
    Retorna la imagen en base64 data URI (listo para usar en <img src="...">)
    o None si qrcode no está instalado o codigo_generacion está vacío.
    """
    if not QR_DISPONIBLE or not codigo_generacion or not str(codigo_generacion).strip():
        return None
    cod = str(codigo_generacion).strip()
    url = URL_CONSULTA_MH.format(cod)
    try:
        qr = qrcode.QRCode(version=1, box_size=tamano, border=borde)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        b64 = base64.b64encode(buf.read()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    except Exception:
        return None
