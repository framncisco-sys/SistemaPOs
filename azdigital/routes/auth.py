# Programador: Oscar Amaya Romero
from __future__ import annotations

import psycopg2
from flask import Blueprint, flash, redirect, render_template, request, session, url_for
from werkzeug.security import generate_password_hash

from azdigital.decorators import login_required
from azdigital.services.auth_service import verificar_password
from database import ConexionDB
from azdigital.repositories import historial_usuarios_repo, usuarios_repo

bp = Blueprint("auth", __name__)


def _registrar_historial(evento: str, usuario_id=None, username=None, detalle=None):
    """Registra evento en historial. No falla si la tabla no existe."""
    try:
        db = ConexionDB()
        conn = psycopg2.connect(**db.config)
        cur = conn.cursor()
        ip = request.remote_addr if request else None
        ua = (request.user_agent.string[:500] if request and request.user_agent else None)
        historial_usuarios_repo.registrar(
            cur, evento,
            usuario_id=usuario_id, username=username, detalle=detalle,
            ip_address=ip, user_agent=ua,
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception:
        pass


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user_in = request.form.get("usuario", "").strip()
        pass_in = request.form.get("password", "").strip()

        db = ConexionDB()
        conn = None
        try:
            conn = psycopg2.connect(**db.config)
            cur = conn.cursor()
            u = usuarios_repo.get_usuario_login(cur, user_in)
            cur.close()
            conn.close()
        except Exception as e:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
            # Mensaje útil para entorno local (evita "no hace nada")
            try:
                msg = str(e)
            except Exception:
                msg = repr(e)
            return render_template("login.html", error=f"Error conectando a la base de datos: {msg}")

        if not u:
            _registrar_historial(
                historial_usuarios_repo.EVENTO_LOGIN_FALLO,
                username=user_in,
                detalle="Usuario no encontrado",
            )
            return render_template("login.html", error="Usuario o clave incorrectos")

        user_id, username, password_hash, rol, sucursal_id, empresa_id = u[:6]
        if not verificar_password(password_hash, pass_in):
            _registrar_historial(
                historial_usuarios_repo.EVENTO_LOGIN_FALLO,
                usuario_id=user_id,
                username=username,
                detalle="Contraseña incorrecta",
            )
            return render_template("login.html", error="Usuario o clave incorrectos")

        _registrar_historial(
            historial_usuarios_repo.EVENTO_LOGIN_OK,
            usuario_id=user_id,
            username=username,
        )
        session.clear()
        session["user_id"] = user_id
        session["username"] = (username or "").strip()
        session["rol"] = str(rol).strip().upper()
        session["sucursal_id"] = sucursal_id
        session["empresa_id"] = int(empresa_id) if empresa_id else 1
        try:
            from azdigital.repositories import empresas_repo
            conn2 = psycopg2.connect(**db.config)
            cur2 = conn2.cursor()
            emp = empresas_repo.get_empresa(cur2, session["empresa_id"])
            session["empresa_nombre"] = (emp[1] or emp[9] or "Empresa") if emp and len(emp) > 9 else "Empresa"
            cur2.close()
            conn2.close()
        except Exception:
            session["empresa_nombre"] = "Empresa"
        return redirect(url_for("core.index"))

    return render_template("login.html")


@bp.route("/logout")
def logout():
    uid = session.get("user_id")
    uname = session.get("username")
    if uid or uname:
        _registrar_historial(
            historial_usuarios_repo.EVENTO_LOGOUT,
            usuario_id=uid,
            username=uname,
        )
    session.clear()
    return redirect(url_for("auth.login"))


@bp.route("/cambiar_password", methods=["GET", "POST"])
@login_required
def cambiar_password():
    if request.method == "POST":
        actual = (request.form.get("password_actual") or "").strip()
        nueva = (request.form.get("password_nueva") or "").strip()
        confirmar = (request.form.get("password_confirmar") or "").strip()
        if not actual or not nueva or not confirmar:
            return render_template("cambiar_password.html", error="Complete todos los campos.")
        if nueva != confirmar:
            return render_template("cambiar_password.html", error="La nueva contraseña no coincide.")
        if len(nueva) < 4:
            return render_template("cambiar_password.html", error="La contraseña debe tener al menos 4 caracteres.")
        db = ConexionDB()
        conn = psycopg2.connect(**db.config)
        cur = conn.cursor()
        try:
            u = usuarios_repo.get_usuario_login(cur, session.get("username", ""))
            if not u:
                return render_template("cambiar_password.html", error="Usuario no encontrado.")
            if not verificar_password(u[2], actual):
                return render_template("cambiar_password.html", error="Contraseña actual incorrecta.")
            usuarios_repo.actualizar_password(cur, session["user_id"], generate_password_hash(nueva))
            conn.commit()
            _registrar_historial(
                historial_usuarios_repo.EVENTO_CAMBIO_PASSWORD,
                usuario_id=session["user_id"],
                username=session.get("username"),
                detalle="Contraseña cambiada",
            )
            flash("Contraseña actualizada correctamente.", "success")
            return redirect(url_for("core.index"))
        finally:
            cur.close()
            conn.close()
    return render_template("cambiar_password.html")

