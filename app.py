from flask import Flask, render_template, request, redirect, url_for, session
from flask_sqlalchemy import SQLAlchemy
from apscheduler.schedulers.background import BackgroundScheduler
from urllib.parse import quote_plus
from datetime import datetime
from zoneinfo import ZoneInfo
from email.message import EmailMessage
import smtplib
import traceback
import uuid
import os

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'clave_secreta_super_segura')

# Zona horaria de la aplicación
ZONA_HORARIA = os.environ.get('APP_TIMEZONE', 'America/Mexico_City')
TZ = ZoneInfo(ZONA_HORARIA)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
SQLITE_PATH = os.path.join(BASE_DIR, 'recordatorios.db')


def construir_database_uri():
    # Si ya defines DATABASE_URL completa (ej. postgresql://... o mysql+pymysql://...), la usa
    database_url = os.environ.get('DATABASE_URL', '').strip()
    if database_url:
        if database_url.startswith('postgres://'):
            database_url = database_url.replace('postgres://', 'postgresql://', 1)
        return database_url

    # Variables para servidor SQL externo (MySQL o PostgreSQL)
    db_dialect = os.environ.get('DB_DIALECT', 'sqlite').strip().lower()  # 'mysql', 'postgresql' o 'sqlite'
    db_user = os.environ.get('DB_USER', '').strip()
    db_password = quote_plus(os.environ.get('DB_PASSWORD', '').strip())
    db_host = os.environ.get('DB_HOST', 'localhost').strip()
    db_port = os.environ.get('DB_PORT', '').strip()
    db_name = os.environ.get('DB_NAME', '').strip()

    if db_dialect in ('mysql', 'mariadb') and db_user and db_name:
        port = db_port or '3306'
        return f"mysql+pymysql://{db_user}:{db_password}@{db_host}:{port}/{db_name}?charset=utf8mb4"

    if db_dialect in ('postgresql', 'postgres') and db_user and db_name:
        port = db_port or '5432'
        return f"postgresql+psycopg://{db_user}:{db_password}@{db_host}:{port}/{db_name}"

    # Respaldo local en SQLite
    return f"sqlite:///{SQLITE_PATH}"


app.config['SQLALCHEMY_DATABASE_URI'] = construir_database_uri()
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_pre_ping': True,   # Reconecta automáticamente si el servidor SQL cierra conexiones inactivas
    'pool_recycle': 280,     # Evita timeouts de conexión en MySQL/hosting
}

db = SQLAlchemy(app)

# Configuración SMTP
SMTP_SERVER = os.environ.get('SMTP_SERVER', 'smtp.gmail.com')
SMTP_PORT = int(os.environ.get('SMTP_PORT', 587))
SMTP_EMAIL = os.environ.get('SMTP_EMAIL', 'recordatorios08@gmail.com').strip()
SMTP_PASSWORD = os.environ.get('SMTP_PASSWORD', 'pohsrtbahnbtxaah').replace(' ', '').strip()


# --- MODELOS DE BASE DE DATOS SQL ---
class Usuario(db.Model):
    __tablename__ = 'usuarios'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False)
    correo = db.Column(db.String(120), unique=True, nullable=False)
    actividades = db.relationship(
        'Actividad',
        backref='usuario',
        lazy=True,
        cascade='all, delete-orphan'
    )


class Actividad(db.Model):
    __tablename__ = 'actividades'

    id = db.Column(db.String(64), primary_key=True)
    titulo = db.Column(db.String(200), nullable=False)
    fecha_hora = db.Column(db.String(30), nullable=False)      # Ej. 2026-12-07T15:00
    fecha_legible = db.Column(db.String(30), nullable=False)   # Ej. 07/12/2026 15:00
    enviado = db.Column(db.Boolean, default=False, nullable=False)
    usuario_id = db.Column(
        db.Integer,
        db.ForeignKey('usuarios.id', ondelete='CASCADE'),
        nullable=False
    )


with app.app_context():
    db.create_all()


# --- ENVÍO DE CORREO ELECTRÓNICO ---
def enviar_correo(actividad_id, destinatario, nombre_usuario, titulo_actividad, hora_programada):
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        print(f"[AVISO] Correo no enviado ({titulo_actividad}): faltan credenciales SMTP.")
        return False

    try:
        msg = EmailMessage()
        msg['Subject'] = f"Recordatorio: {titulo_actividad}"
        msg['From'] = SMTP_EMAIL
        msg['To'] = destinatario

        cuerpo = (
            f"Hola {nombre_usuario},\n\n"
            f"Este es un recordatorio de tu actividad programada:\n"
            f"• Actividad: {titulo_actividad}\n"
            f"• Fecha y hora: {hora_programada}\n\n"
            f"¡Que tengas un excelente día!"
        )
        msg.set_content(cuerpo)

        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=15) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(SMTP_EMAIL, SMTP_PASSWORD)
            server.send_message(msg)

        with app.app_context():
            act = db.session.get(Actividad, actividad_id)
            if act:
                act.enviado = True
                db.session.commit()

        print(f"[ÉXITO] Correo enviado a {destinatario} por: {titulo_actividad}")
        return True

    except smtplib.SMTPAuthenticationError as e:
        print(f"[ERROR SMTP AUTH] Revisa SMTP_EMAIL y la contraseña de aplicación de 16 caracteres: {e}")
    except Exception as e:
        print(f"[ERROR] No se pudo enviar el correo a {destinatario}: {e}")
        traceback.print_exc()

    return False


scheduler = BackgroundScheduler(timezone=TZ)
scheduler.start()


def programar_job_actividad(act):
    fecha_objetivo = datetime.strptime(act.fecha_hora, '%Y-%m-%dT%H:%M').replace(tzinfo=TZ)
    ahora = datetime.now(TZ)
    nombre_usuario = act.usuario.nombre if act.usuario else str(act.usuario_id)
    correo = act.usuario.correo if act.usuario else ''

    if fecha_objetivo > ahora and correo and not act.enviado:
        scheduler.add_job(
            func=enviar_correo,
            trigger='date',
            run_date=fecha_objetivo,
            args=[act.id, correo, nombre_usuario, act.titulo, act.fecha_legible],
            id=str(act.id),
            replace_existing=True
        )
        return True
    return False


def reprogramar_actividades_pendientes():
    with app.app_context():
        actividades = Actividad.query.filter_by(enviado=False).all()
        for act in actividades:
            try:
                programar_job_actividad(act)
            except Exception as e:
                print(f"[ERROR] Al reprogramar actividad {act.id}: {e}")


reprogramar_actividades_pendientes()


# --- RUTAS ---
@app.route('/', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        nombre = (request.form.get('nombre') or '').strip()
        correo = (request.form.get('correo') or '').strip().lower()

        if nombre and correo:
            usuario = Usuario.query.filter_by(correo=correo).first()
            if not usuario:
                usuario = Usuario(nombre=nombre, correo=correo)
                db.session.add(usuario)
            else:
                usuario.nombre = nombre
            db.session.commit()

            session['usuario_id'] = usuario.id
            session['nombre'] = usuario.nombre
            session['correo'] = usuario.correo
            return redirect(url_for('dashboard'))

    return render_template('login.html')


@app.route('/dashboard', methods=['GET', 'POST'])
def dashboard():
    if 'usuario_id' not in session:
        return redirect(url_for('login'))

    usuario = db.session.get(Usuario, session['usuario_id'])
    if not usuario:
        session.clear()
        return redirect(url_for('login'))

    if request.method == 'POST':
        actividad_titulo = (request.form.get('actividad') or '').strip()
        fecha_hora_str = (request.form.get('fecha_hora') or '').strip()

        if actividad_titulo and fecha_hora_str:
            try:
                fecha_objetivo = datetime.strptime(fecha_hora_str, '%Y-%m-%dT%H:%M').replace(tzinfo=TZ)
                if fecha_objetivo > datetime.now(TZ):
                    id_tarea = str(uuid.uuid4())
                    fecha_legible = fecha_objetivo.strftime('%d/%m/%Y %H:%M')

                    nueva_act = Actividad(
                        id=id_tarea,
                        titulo=actividad_titulo,
                        fecha_hora=fecha_hora_str,
                        fecha_legible=fecha_legible,
                        enviado=False,
                        usuario_id=usuario.id
                    )
                    db.session.add(nueva_act)
                    db.session.commit()

                    nueva_act = db.session.get(Actividad, id_tarea)
                    programar_job_actividad(nueva_act)
                else:
                    print(f"[AVISO] La fecha {fecha_hora_str} ya pasó para la zona horaria {ZONA_HORARIA}.")
            except ValueError as e:
                print(f"[ERROR] Formato de fecha inválido ({fecha_hora_str}): {e}")

    lista_usuario = Actividad.query.filter_by(usuario_id=usuario.id).all()
    return render_template(
        'dashboard.html',
        nombre=usuario.nombre,
        correo=usuario.correo,
        actividades=lista_usuario
    )


@app.route('/cerrar_sesion')
@app.route('/logout')
def cerrar_sesion():
    session.clear()
    return redirect(url_for('login'))


@app.route('/cancelar/<actividad_id>', methods=['POST'])
def cancelar_actividad(actividad_id):
    if 'usuario_id' not in session:
        return redirect(url_for('login'))

    actividad = Actividad.query.filter_by(id=actividad_id, usuario_id=session['usuario_id']).first()
    if actividad:
        try:
            scheduler.remove_job(str(actividad.id))
        except Exception:
            pass

        db.session.delete(actividad)
        db.session.commit()

    return redirect(url_for('dashboard'))


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True, use_reloader=False)