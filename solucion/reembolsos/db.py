"""Persistencia. Es el único módulo que conoce el motor de base de datos (SQLite)."""
import json
import sqlite3
from contextlib import contextmanager

ESQUEMA = """
CREATE TABLE IF NOT EXISTS mensajes(
  id TEXT PRIMARY KEY, fecha TEXT, remitente TEXT, asunto TEXT, cuerpo TEXT, adjuntos TEXT,
  clasificacion TEXT, detalle TEXT);
CREATE TABLE IF NOT EXISTS solicitudes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, mensaje_id TEXT, canal TEXT NOT NULL, empleado_id TEXT NOT NULL,
  recibida TEXT NOT NULL, descripcion TEXT, categoria TEXT, fecha_gasto TEXT, moneda TEXT DEFAULT 'PYG',
  monto_declarado INTEGER, monto_comprobante INTEGER, monto_reembolsable INTEGER,
  emisor TEXT, ruc_emisor TEXT, ruc_cliente TEXT, timbrado TEXT, numero TEXT, direccion TEXT,
  noches INTEGER, items TEXT, archivo TEXT, ruta TEXT, huella TEXT, legible INTEGER, confianza REAL,
  metodo_extraccion TEXT, aprobacion_previa TEXT, justificacion TEXT, fecha_declarada TEXT,
  tipo_cambio REAL, aceptados TEXT,
  clave TEXT, estado TEXT NOT NULL, motivo TEXT, hallazgos TEXT, lote TEXT, actualizada TEXT);
-- Garantía a nivel de base: un comprobante no puede estar vivo en dos solicitudes a la vez.
CREATE UNIQUE INDEX IF NOT EXISTS ux_comprobante ON solicitudes(clave)
  WHERE clave IS NOT NULL AND estado <> 'RECHAZADA';
CREATE TABLE IF NOT EXISTS aprobaciones(
  id INTEGER PRIMARY KEY AUTOINCREMENT, solicitud_id INTEGER NOT NULL REFERENCES solicitudes(id),
  nivel INTEGER NOT NULL, aprobador_id TEXT NOT NULL, asignada TEXT NOT NULL, vence TEXT NOT NULL,
  recordada INTEGER DEFAULT 0, decision TEXT, decidida TEXT, comentario TEXT, razon TEXT);
CREATE TABLE IF NOT EXISTS eventos(
  id INTEGER PRIMARY KEY AUTOINCREMENT, fecha TEXT NOT NULL, solicitud_id INTEGER, actor TEXT NOT NULL,
  accion TEXT NOT NULL, detalle TEXT);
CREATE TRIGGER IF NOT EXISTS eventos_sin_update BEFORE UPDATE ON eventos
  BEGIN SELECT RAISE(ABORT,'La bitácora es de solo agregado'); END;
CREATE TRIGGER IF NOT EXISTS eventos_sin_delete BEFORE DELETE ON eventos
  BEGIN SELECT RAISE(ABORT,'La bitácora es de solo agregado'); END;
CREATE TABLE IF NOT EXISTS notificaciones(
  id INTEGER PRIMARY KEY AUTOINCREMENT, fecha TEXT, tipo TEXT, destinatario TEXT, asunto TEXT, cuerpo TEXT,
  solicitud_id INTEGER, estado TEXT DEFAULT 'PENDIENTE', intentos INTEGER DEFAULT 0, proximo TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS lotes(
  id TEXT PRIMARY KEY, fecha TEXT, usuario TEXT, cantidad INTEGER, total INTEGER, sha256 TEXT);
"""


def conectar(ruta=":memory:"):
    con = sqlite3.connect(str(ruta), isolation_level=None, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    if str(ruta) != ":memory:":
        con.execute("PRAGMA journal_mode=WAL")
    con.executescript(ESQUEMA)
    return con


@contextmanager
def transaccion(con):
    """Todo o nada: si algo falla, no quedan estados a medias. Admite anidamiento."""
    if con.in_transaction:
        yield con
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def insertar(con, tabla, datos):
    cols = ",".join(datos)
    return con.execute(f"INSERT INTO {tabla}({cols}) VALUES({','.join('?' * len(datos))})",
                       list(datos.values())).lastrowid


def actualizar(con, tabla, id_, datos):
    con.execute(f"UPDATE {tabla} SET {','.join(c + '=?' for c in datos)} WHERE id=?",
                [*datos.values(), id_])


def solicitud(con, id_):
    f = con.execute("SELECT * FROM solicitudes WHERE id=?", (id_,)).fetchone()
    return a_dict(f) if f else None


def a_dict(f):
    d = dict(f)
    for c in ("items", "hallazgos", "aceptados"):
        d[c] = json.loads(d[c]) if d.get(c) else []
    return d


def codigo(id_):
    return f"SOL-{id_:05d}"
