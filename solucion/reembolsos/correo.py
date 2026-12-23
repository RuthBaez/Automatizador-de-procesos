"""Adaptadores de Microsoft 365 (Graph): lectura del buzón compartido y envío de avisos."""
import base64
import html
import logging
import os
import re
import time
from datetime import datetime, timedelta

import requests

from . import db

log = logging.getLogger(__name__)
GRAPH = "https://graph.microsoft.com/v1.0"
MAX_INTENTOS = 6


class Graph:
    """Cliente mínimo con credenciales de aplicación. Permisos: Mail.ReadWrite y Mail.Send, acotados a UN buzón."""

    def __init__(self, sesion=None, dormir=time.sleep):
        self.s, self.dormir, self.token, self.vence = sesion or requests.Session(), dormir, None, 0
        self.buzon = os.environ["GRAPH_BUZON"]

    def _token(self):
        if time.time() > self.vence - 60:
            r = self.s.request(
                "POST", f"https://login.microsoftonline.com/{os.environ['GRAPH_TENANT_ID']}/oauth2/v2.0/token",
                data={"client_id": os.environ["GRAPH_CLIENT_ID"], "grant_type": "client_credentials",
                      "client_secret": os.environ["GRAPH_CLIENT_SECRET"],
                      "scope": "https://graph.microsoft.com/.default"}, timeout=30)
            r.raise_for_status()
            self.token, self.vence = r.json()["access_token"], time.time() + r.json()["expires_in"]
        return self.token

    def pedir(self, metodo, ruta, **kw):
        """Reintenta GET/PATCH ante cortes, 429 y 5xx. Los envíos no se repiten aquí: lo hace la cola."""
        intentos = 1 if metodo == "POST" else 4
        for i in range(intentos):
            ultimo, espera = i == intentos - 1, 2 ** i
            try:
                r = self.s.request(metodo, ruta if ruta.startswith("https") else GRAPH + ruta, timeout=30,
                                   headers={"Authorization": f"Bearer {self._token()}"}, **kw)
                if ultimo or (r.status_code != 429 and r.status_code < 500):
                    r.raise_for_status()
                    return r
                espera = int(r.headers.get("Retry-After", espera))
            except (requests.ConnectionError, requests.Timeout):
                if ultimo:
                    raise
            self.dormir(espera)

    def leer_buzon(self):
        ruta = (f"/users/{self.buzon}/mailFolders/inbox/messages?$filter=isRead eq false&$top=50"
                "&$select=id,internetMessageId,subject,body,from,receivedDateTime,hasAttachments")
        while ruta:
            pagina = self.pedir("GET", ruta).json()
            for m in pagina["value"]:
                adjuntos = []
                if m["hasAttachments"]:
                    lista = self.pedir("GET", f"/users/{self.buzon}/messages/{m['id']}/attachments").json()["value"]
                    adjuntos = [(a["name"], base64.b64decode(a["contentBytes"])) for a in lista
                                if a.get("@odata.type") == "#microsoft.graph.fileAttachment" and not a.get("isInline")]
                fecha = datetime.fromisoformat(m["receivedDateTime"].replace("Z", "+00:00")).astimezone()
                yield {"id": m["internetMessageId"], "graph_id": m["id"], "fecha": fecha.replace(tzinfo=None),
                       "remitente": m["from"]["emailAddress"]["address"].lower(), "asunto": m["subject"] or "",
                       "cuerpo": texto_plano(m["body"]), "adjuntos": adjuntos}
            ruta = pagina.get("@odata.nextLink")

    def marcar_leido(self, msg):
        self.pedir("PATCH", f"/users/{self.buzon}/messages/{msg['graph_id']}", json={"isRead": True})

    def enviar(self, para, asunto, cuerpo):
        self.pedir("POST", f"/users/{self.buzon}/sendMail", json={"message": {
            "subject": asunto, "body": {"contentType": "Text", "content": cuerpo},
            "toRecipients": [{"emailAddress": {"address": para}}]}})


def texto_plano(cuerpo):
    t = cuerpo.get("content") or ""
    if cuerpo.get("contentType", "").lower() == "html":
        t = html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(style|script).*?</\1>", " ", t)))
    return re.sub(r"[ \t]+", " ", t).strip()


def despachar(con, enviar, ahora):
    """Vacía la cola de avisos. Espera creciente entre intentos; tras 6 fallas queda FALLIDA y visible en el panel."""
    enviados = 0
    for n in con.execute("SELECT * FROM notificaciones WHERE estado='PENDIENTE' AND proximo<=? ORDER BY id",
                         (ahora.isoformat(),)).fetchall():
        intento = n["intentos"] + 1
        try:
            enviar(n["tipo"], n["destinatario"], n["asunto"], n["cuerpo"])
        except requests.RequestException as e:  # falla de red o del servicio: se reprograma, no se pierde
            log.warning("aviso %s falló (intento %s): %s", n["id"], intento, type(e).__name__)
            db.actualizar(con, "notificaciones", n["id"], {
                "intentos": intento, "error": type(e).__name__,
                "estado": "FALLIDA" if intento >= MAX_INTENTOS else "PENDIENTE",
                "proximo": (ahora + timedelta(minutes=2 ** intento)).isoformat()})
        else:
            db.actualizar(con, "notificaciones", n["id"], {"estado": "ENVIADA", "intentos": intento})
            enviados += 1
    return enviados


def transporte(graph):
    """Correo por Graph; las alertas van además al canal de Teams si hay webhook configurado."""
    hook = os.getenv("TEAMS_WEBHOOK_ALERTAS")

    def enviar(tipo, para, asunto, cuerpo):
        graph.enviar(para, asunto, f"{cuerpo}\n\n{os.getenv('URL_PORTAL', '')}")
        if tipo == "ALERTA" and hook:
            tarjeta = {"type": "AdaptiveCard", "version": "1.4", "body": [
                {"type": "TextBlock", "weight": "Bolder", "text": asunto, "wrap": True},
                {"type": "TextBlock", "text": cuerpo, "wrap": True}]}
            try:
                requests.post(hook, timeout=15, json={"type": "message", "attachments": [{
                    "contentType": "application/vnd.microsoft.card.adaptive", "content": tarjeta}]}).raise_for_status()
            except requests.RequestException as e:  # el correo ya salió: no se repite por una falla de Teams
                log.warning("Teams no disponible: %s", type(e).__name__)
    return enviar
