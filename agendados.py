# -*- coding: utf-8 -*-
"""
IDM - envios agendados (26/11/2026). Mensagem unica (texto ou imagem) para o WhatsApp do Xandao
num horario marcado, rodando no servidor (nao depende do notebook).
Fila em escuta_agendados/{id}: quando (ISO horario de SP), tipo texto|imagem, texto, legenda,
png_b64, fone (opcional, padrao DIARIO_FONE), status pendente|enviado|falha, tentativas, log.
Job a cada 1 min. Falhou: tenta de novo a cada 10 min, ate 8 vezes; depois vira "falha" e aparece no /saude.
"""
import os, base64, datetime as dt
import firebase_writer as _fw

COLL = "escuta_agendados"
MAX_TENT = 8
ST = {"ultima": None, "enviados": 0, "falhas": [], "erro": None, "pendentes": 0}

def _sp_now():
    return dt.datetime.utcnow() - dt.timedelta(hours=3)

def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%S")

def rodar():
    import diario as _d
    db = _fw._get_db()
    if not db:
        return
    agora = _sp_now()
    ST["ultima"] = _iso(agora)
    pend = 0
    try:
        for doc in db.collection(COLL).where("status", "==", "pendente").stream():
            x = doc.to_dict() or {}
            pend += 1
            if str(x.get("quando") or "9999") > _iso(agora):
                continue
            if x.get("proxima") and str(x["proxima"]) > _iso(agora):
                continue
            fone = x.get("fone") or None
            try:
                if x.get("tipo") == "imagem":
                    r = _d.enviar_imagem(base64.b64decode(x.get("png_b64") or ""), fone, x.get("legenda") or "")
                    if r.get("ok") and x.get("texto"):
                        _d.enviar(x["texto"], fone)
                else:
                    r = _d.enviar(x.get("texto") or "", fone)
            except Exception as e:
                r = {"ok": False, "erro": repr(e)[:160]}
            tent = int(x.get("tentativas") or 0) + 1
            log = (x.get("log") or [])[-10:] + ["%s ok=%s %s" % (_iso(agora), r.get("ok"), r.get("erro") or "")]
            if r.get("ok"):
                doc.reference.set({"status": "enviado", "enviado_em": _iso(agora), "tentativas": tent, "log": log, "png_b64": None}, merge=True)
                ST["enviados"] += 1
                pend -= 1
            elif tent >= MAX_TENT:
                doc.reference.set({"status": "falha", "tentativas": tent, "log": log}, merge=True)
                ST["falhas"] = (ST["falhas"] + [doc.id])[-10:]
                pend -= 1
            else:
                doc.reference.set({"tentativas": tent, "log": log, "proxima": _iso(agora + dt.timedelta(minutes=10))}, merge=True)
        ST["pendentes"] = pend
        ST["erro"] = None
    except Exception as e:
        ST["erro"] = repr(e)[:160]

def saude():
    return dict(ST)

def iniciar(sched):
    if sched is None:
        return
    import coletor as _col
    try:
        _col.registrar_extra("agendados", saude)
    except Exception:
        pass
    sched.add_job(rodar, "interval", minutes=1)
    print("[agendados] ligado (1 min)", flush=True)
