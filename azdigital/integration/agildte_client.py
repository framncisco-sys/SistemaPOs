# Programador: Oscar Amaya Romero
"""
Cliente HTTP para el backend central Django REST (AgilDTE / prefijo /api/).

Configuración (variables de entorno; sin credenciales en código):
  - AGILDTE_BASE_URL o VITE_AGILDTE_BASE_URL: URL base HTTPS (sin barra final).
    Ej.: https://api.midominio.com
  - AGILDTE_USERNAME / AGILDTE_PASSWORD: usuario restringido a una empresa (no superusuario).

Autenticación:
  - POST {BASE}/api/auth/login/ con JSON {"username"|"email", "password"}
  - Cabecera Authorization: Bearer <access>
  - Renovación: POST {BASE}/api/token/refresh/ con {"refresh": "<refresh>"}

Multi-empresa:
  - empresa_id proviene del login (empresa_default.id) o de la selección del usuario.
  - En cada petición se envía en query (?empresa_id=) o en el cuerpo (empresa / empresa_id)
    según el endpoint; este cliente no usa X-Company-ID.

Equivale en frontend (Vite) a axios/fetch con interceptores de request/response:
  - request: adjuntar Bearer y, donde aplique, empresa_id.
  - response: si 401, intentar refresh y repetir una vez; si 403, empresa no permitida.

---------------------------------------------------------------------------
POST /api/ventas/crear-con-detalles/ — cuerpo JSON esperado (plantilla)

  El serializer real del backend puede nombrar campos distinto; ajuste
  `build_crear_venta_con_detalles_payload()` o el dict que le pasen tras
  validar contra el código Django (VentaCrearConDetallesSerializer o similar).

  Campos que suelen ser obligatorios en integraciones DTE El Salvador:

  empresa_id (int)
      Obligatorio. Debe coincidir con una empresa asignada al usuario JWT.

  tipo_dte (str)
      Código MH del documento, p. ej. "01" factura consumidor final, "03" crédito fiscal.

  tipo_pago (str)
      Ej. "EFECTIVO", "TARJETA", "TRANSFERENCIA" (según catálogo del backend).

  detalles (list[dict])
      Líneas de venta. Por ítem, el backend suele exigir al menos:
      - producto o producto_id (int): FK al catálogo central.
      - cantidad (number)
      - precio_unitario (number)
      - subtotal (number) o importe gravado según redondeo del serializer

  Cliente / receptor (según reglas del backend):
  - cliente (int, opcional): PK en /api/clientes/ del servidor central.
    Los IDs del POS local solo sirven si el catálogo es el mismo servidor.
  - O campos planos de receptor: nombre_receptor, tipo_documento, numero_documento,
    direccion, correo, telefono, nrc (si aplica CCF), etc.

  totales:
  - total (number), opcional descuento (number), total_bruto (number)

  Otros que algunos serializers exigen:
  - fecha_emision (ISO date), sucursal_id, observaciones, moneda ("USD"), etc.

  Tras crear la venta, emitir DTE (si aplica):
  POST /api/ventas/<id>/generar-dte/?empresa_id=<id>
  (o empresa_id en body si el backend lo documenta así).

CORS: si el POS es navegador, el administrador del backend debe añadir el origen
en CORS_ALLOWED_ORIGINS. Apps nativas o este cliente Python no usan CORS.
---------------------------------------------------------------------------
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import httpx

# Prefijo API del backend central
API_PREFIX = "/api"


class AgilDTEAPIError(Exception):
    """Error HTTP o cuerpo no JSON del backend."""

    def __init__(self, message: str, status_code: int | None = None, body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class AgilDTEUnauthorizedError(AgilDTEAPIError):
    """401: token inválido o expirado; requiere login de nuevo."""


class AgilDTEForbiddenError(AgilDTEAPIError):
    """403: empresa no permitida u otro permiso denegado."""


class AgilDTEAuthError(AgilDTEAPIError):
    """Fallo en login o refresh."""


def resolve_agildte_base_url() -> str:
    """
    Lee la URL base desde entorno. Prioridad:
    AGILDTE_BASE_URL, luego VITE_AGILDTE_BASE_URL (mismo nombre que en Vite),
    luego VITE_AGILDTE_API_URL por compatibilidad.
    """
    for key in ("AGILDTE_BASE_URL", "VITE_AGILDTE_BASE_URL", "VITE_AGILDTE_API_URL"):
        v = (os.environ.get(key) or "").strip().rstrip("/")
        if v:
            return v
    return ""


@dataclass
class LoginProfile:
    """Perfil tras login: tokens y empresa por defecto (PerfilUsuario)."""

    access: str
    refresh: str | None
    empresa_default_id: int | None
    empresas_ids: list[int] = field(default_factory=list)
    raw_user: dict[str, Any] = field(default_factory=dict)


def _parse_empresa_from_login_user(user: dict[str, Any]) -> tuple[int | None, list[int]]:
    empresas_ids: list[int] = []
    default_id: int | None = None
    ed = user.get("empresa_default")
    if isinstance(ed, dict) and ed.get("id") is not None:
        try:
            default_id = int(ed["id"])
        except (TypeError, ValueError):
            default_id = None
    elif ed is not None and not isinstance(ed, dict):
        try:
            default_id = int(ed)
        except (TypeError, ValueError):
            default_id = None

    for key in ("empresas", "empresas_asignadas", "mis_empresas"):
        raw = user.get(key)
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and item.get("id") is not None:
                    try:
                        empresas_ids.append(int(item["id"]))
                    except (TypeError, ValueError):
                        pass
                else:
                    try:
                        empresas_ids.append(int(item))
                    except (TypeError, ValueError):
                        pass
            break

    if default_id is not None and default_id not in empresas_ids:
        empresas_ids.insert(0, default_id)
    return default_id, empresas_ids


def map_tipo_comprobante_pos_a_tipo_dte(tipo_comp: str) -> str:
    """Mapeo POS local (Flask) → código tipo DTE MH común."""
    tc = (tipo_comp or "").strip().upper()
    if tc == "CREDITO_FISCAL":
        return "03"
    if tc == "FACTURA":
        return "01"
    # TICKET u otros: muchos backends usan factura CF o documento interno; ajustar si su API exige otro código.
    return "01"


class AgilDTEClient:
    """
    Cliente síncrono con Bearer, refresh ante 401 y empresa_id en listados/escrituras.
    """

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = 60.0,
        empresa_id: int | None = None,
    ):
        self.base_url = (base_url or resolve_agildte_base_url()).rstrip("/")
        if not self.base_url:
            raise AgilDTEAuthError("Falta AGILDTE_BASE_URL (o VITE_AGILDTE_BASE_URL) en el entorno.")
        self.timeout = timeout
        self._access: str | None = None
        self._refresh: str | None = None
        self._profile: LoginProfile | None = None
        self._empresa_id_explicit: int | None = empresa_id

    @property
    def empresa_id(self) -> int | None:
        if self._empresa_id_explicit is not None:
            return self._empresa_id_explicit
        if self._profile and self._profile.empresa_default_id is not None:
            return self._profile.empresa_default_id
        return None

    def set_empresa_id(self, empresa_id: int | None) -> None:
        """Fija tenant para peticiones (p. ej. usuario eligió otra empresa)."""
        self._empresa_id_explicit = empresa_id

    def _url(self, path: str) -> str:
        p = path if path.startswith("/") else f"/{path}"
        return urljoin(self.base_url + "/", p.lstrip("/"))

    def login(self, username_or_email: str, password: str) -> LoginProfile:
        """POST /api/auth/login/"""
        payload: dict[str, str] = {}
        u = (username_or_email or "").strip()
        if "@" in u:
            payload["email"] = u
        else:
            payload["username"] = u
        payload["password"] = password
        with httpx.Client(timeout=self.timeout) as c:
            r = c.post(self._url(f"{API_PREFIX}/auth/login/"), json=payload)
        if r.status_code >= 400:
            raise AgilDTEAuthError(
                f"Login fallido ({r.status_code}): {r.text[:500]}",
                status_code=r.status_code,
                body=_safe_json(r),
            )
        data = r.json() if r.content else {}
        access = data.get("access") or data.get("token")
        refresh = data.get("refresh")
        if not access:
            raise AgilDTEAuthError("Respuesta de login sin access/token JWT.", body=data)
        user = data.get("user") or data.get("usuario") or data.get("perfil") or {}
        if not isinstance(user, dict):
            user = {}
        default_eid, empresas = _parse_empresa_from_login_user(user)
        self._access = access
        self._refresh = refresh
        self._profile = LoginProfile(
            access=access,
            refresh=refresh,
            empresa_default_id=default_eid,
            empresas_ids=empresas,
            raw_user=user,
        )
        if self._empresa_id_explicit is None and default_eid is not None:
            self._empresa_id_explicit = default_eid
        return self._profile

    def _refresh_access(self) -> bool:
        if not self._refresh:
            return False
        with httpx.Client(timeout=self.timeout) as c:
            r = c.post(
                self._url(f"{API_PREFIX}/token/refresh/"),
                json={"refresh": self._refresh},
            )
        if r.status_code >= 400:
            return False
        data = r.json() if r.content else {}
        new_access = data.get("access")
        if not new_access:
            return False
        self._access = new_access
        if self._profile:
            self._profile.access = new_access
        return True

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data: Any = None,
        _retry_on_401: bool = True,
    ) -> httpx.Response:
        if not self._access:
            raise AgilDTEUnauthorizedError("No autenticado: llame a login() primero.")
        headers = {"Authorization": f"Bearer {self._access}"}
        url = self._url(path)
        with httpx.Client(timeout=self.timeout) as c:
            r = c.request(
                method.upper(),
                url,
                params=params,
                json=json_body,
                data=data,
                headers=headers,
            )
        if r.status_code == 401 and _retry_on_401:
            if self._refresh_access():
                return self.request(
                    method,
                    path,
                    params=params,
                    json_body=json_body,
                    data=data,
                    _retry_on_401=False,
                )
            raise AgilDTEUnauthorizedError(
                "401: sesión expirada o token inválido; vuelva a autenticarse.",
                status_code=401,
                body=_safe_json(r),
            )
        if r.status_code == 403:
            raise AgilDTEForbiddenError(
                "403: sin permiso para esta empresa u operación.",
                status_code=403,
                body=_safe_json(r),
            )
        return r

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        r = self.request("GET", path, params=params)
        if r.status_code >= 400:
            _raise_for_status(r)
        return r.json() if r.content else None

    def post_json(self, path: str, json_body: Any, params: dict[str, Any] | None = None) -> Any:
        r = self.request("POST", path, params=params, json_body=json_body)
        if r.status_code >= 400:
            _raise_for_status(r)
        return r.json() if r.content else None

    def merge_empresa_params(self, params: dict[str, Any] | None) -> dict[str, Any]:
        """Añade empresa_id a query params si falta y hay tenant conocido."""
        out = dict(params or {})
        eid = self.empresa_id
        if eid is not None and "empresa_id" not in out and "empresa" not in out:
            out["empresa_id"] = eid
        return out

    def list_productos(self, extra_params: dict[str, Any] | None = None) -> Any:
        return self.get_json(f"{API_PREFIX}/productos/", params=self.merge_empresa_params(extra_params))

    def list_clientes(self, extra_params: dict[str, Any] | None = None) -> Any:
        return self.get_json(f"{API_PREFIX}/clientes/", params=self.merge_empresa_params(extra_params))

    def create_cliente(self, body: dict[str, Any]) -> Any:
        b = dict(body)
        eid = self.empresa_id
        if eid is not None:
            b.setdefault("empresa_id", eid)
            b.setdefault("empresa", eid)
        return self.post_json(f"{API_PREFIX}/clientes/", json_body=b)

    def crear_venta_con_detalles(self, body: dict[str, Any]) -> Any:
        b = dict(body)
        eid = self.empresa_id
        if eid is not None:
            b.setdefault("empresa_id", eid)
            b.setdefault("empresa", eid)
        return self.post_json(f"{API_PREFIX}/ventas/crear-con-detalles/", json_body=b)

    def generar_dte_venta(self, venta_id: int, extra_params: dict[str, Any] | None = None) -> Any:
        params = self.merge_empresa_params(extra_params)
        return self.post_json(
            f"{API_PREFIX}/ventas/{int(venta_id)}/generar-dte/",
            json_body={},
            params=params,
        )


def _safe_json(r: httpx.Response) -> Any:
    try:
        return r.json()
    except Exception:
        return (r.text or "")[:2000]


def _raise_for_status(r: httpx.Response) -> None:
    code = r.status_code
    body = _safe_json(r)
    msg = f"Error API ({code})"
    if code == 401:
        raise AgilDTEUnauthorizedError(msg, status_code=code, body=body)
    if code == 403:
        raise AgilDTEForbiddenError(msg, status_code=code, body=body)
    raise AgilDTEAPIError(msg, status_code=code, body=body)


def build_crear_venta_con_detalles_payload(
    *,
    empresa_id: int,
    tipo_comprobante_pos: str,
    tipo_pago: str,
    lineas: list[Any],
    total_neto: float,
    total_bruto: float,
    descuento: float,
    cliente_id: int | None,
    cliente_nombre_ticket: str,
    receptor: dict[str, Any] | None = None,
    venta_local_id: int | None = None,
) -> dict[str, Any]:
    """
    Construye el JSON para POST /api/ventas/crear-con-detalles/.

    `lineas` puede ser lista de LineaVenta (ventas_service) o dicts con
    producto_id, cantidad, precio_unitario, subtotal.

    `receptor`: datos del comprador si el backend no usa solo cliente_id.
    Si no se pasa y hay cliente_id, se envía cliente=<id> para el catálogo central.

    Incluye referencia_externa con el id local de venta para trazabilidad (ignorable por el backend).
    """
    tipo_dte = map_tipo_comprobante_pos_a_tipo_dte(tipo_comprobante_pos)
    detalles: list[dict[str, Any]] = []
    for ln in lineas:
        if hasattr(ln, "producto_id"):
            pid = int(ln.producto_id)
            cant = float(ln.cantidad)
            pu = float(ln.precio_unitario)
            st = float(ln.subtotal)
        elif isinstance(ln, dict):
            pid = int(ln.get("producto_id") or ln.get("producto") or ln.get("id"))
            cant = float(ln.get("cantidad", 0))
            pu = float(ln.get("precio_unitario", 0))
            st = float(ln.get("subtotal", cant * pu))
        else:
            continue
        detalles.append(
            {
                "producto_id": pid,
                "producto": pid,
                "cantidad": cant,
                "precio_unitario": round(pu, 8),
                "subtotal": round(st, 2),
            }
        )

    body: dict[str, Any] = {
        "empresa_id": empresa_id,
        "empresa": empresa_id,
        "tipo_dte": tipo_dte,
        "tipo_comprobante": (tipo_comprobante_pos or "").strip().upper(),
        "tipo_pago": (tipo_pago or "EFECTIVO").strip().upper(),
        "detalles": detalles,
        "total": round(float(total_neto), 2),
        "total_bruto": round(float(total_bruto), 2),
        "descuento": round(float(descuento or 0), 2),
    }
    if cliente_id is not None:
        body["cliente"] = int(cliente_id)
        body["cliente_id"] = int(cliente_id)
    body["receptor_nombre"] = (cliente_nombre_ticket or "Consumidor Final").strip() or "Consumidor Final"
    if receptor:
        body["receptor"] = receptor
    if venta_local_id is not None:
        body["referencia_externa"] = f"pos-local-{venta_local_id}"
    return body


def client_from_env() -> AgilDTEClient:
    """Instancia cliente con URL de entorno y opcional AGILDTE_EMPRESA_ID para forzar tenant."""
    raw_eid = (os.environ.get("AGILDTE_EMPRESA_ID") or "").strip()
    eid = int(raw_eid) if raw_eid.isdigit() else None
    return AgilDTEClient(empresa_id=eid)


def login_client_from_env() -> AgilDTEClient:
    """
    Crea cliente, lee AGILDTE_USERNAME y AGILDTE_PASSWORD, ejecuta login.
    """
    user = (os.environ.get("AGILDTE_USERNAME") or os.environ.get("AGILDTE_USER") or "").strip()
    password = os.environ.get("AGILDTE_PASSWORD") or ""
    if not user or not password:
        raise AgilDTEAuthError("Defina AGILDTE_USERNAME y AGILDTE_PASSWORD en el entorno del servidor POS.")
    cli = client_from_env()
    cli.login(user, password)
    return cli


def debe_generar_dte_remoto(tipo_comprobante_pos: str) -> bool:
    """Regla por defecto: solo documentos fiscalizables en MH."""
    tc = (tipo_comprobante_pos or "").strip().upper()
    return tc in ("FACTURA", "CREDITO_FISCAL")

