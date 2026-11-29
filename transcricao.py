# -*- coding: utf-8 -*-
"""
IDM - Transcricao automatica dos audios NOVOS (28/11/2026, aprovado pelo Xandao).

A cada ciclo do coletor (conversas com mensagem nova), os audios do dia sem transcricao entram na fila.
Provedor:
  - OPENAI_API_KEY presente -> baixa o audio pelo CE (message/download-image) e transcreve na OpenAI
    (modelo TRANSCR_MODELO, com vocabulario da clinica). Arquivo so em memoria, nunca guardado.
  - sem a chave -> usa a transcricao do proprio CE (message/transcribe).
  - TRANSCR_PROVEDOR=openai|ce forca um dos dois.
O texto vai para o campo `transcricao` da mensagem no banco (o mesmo que o Jarbas, o termometro e o Diario ja leem).
"""
import os, json, time, uuid, threading, queue, datetime as dt
import urllib.request, urllib.error, urllib.parse

import firebase_writer as _fw

ON = os.environ.get("TRANSCR_ON", "1") != "0"
MODELO = os.environ.get("TRANSCR_MODELO", "gpt-4o-transcribe")
VOCAB = os.environ.get("TRANSCR_VOCAB", "Instituto Dayane Mafra, Dra. Dayane, pós-operatório, lipedema, drenagem linfática, "
                       "lipoaspiração, abdominoplastia, mamoplastia, fibrose, seroma, Avaliação, Alphaville, Barueri")
_AUDIO = ("audio", "ptt", "voice")
ST = {"provedor": None, "fila": 0, "feitos": 0, "erros": 0, "expirados": 0, "ultimo_erro": None, "ultimo_em": None,
      "por_provedor": {"openai": 0, "ce": 0}}
_Q = queue.Queue()
_VISTOS = set()


def provedor():
    p = os.environ.get("TRANSCR_PROVEDOR")
    if p in ("openai", "ce"):
        return p
    return "openai" if os.environ.get("OPENAI_API_KEY") else "ce"

def _iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

def _openai(audio_bytes, mime="audio/ogg"):
    key = os.environ["OPENAI_API_KEY"]
    ext = "ogg" if "ogg" in (mime or "") else ("mp3" if "mpeg" in (mime or "") else "m4a" if "mp4" in (mime or "") else "ogg")

    def chamar(modelo):
        b = "----idm" + uuid.uuid4().hex
        partes = []
        for k, v in (("model", modelo), ("language", "pt"), ("prompt", VOCAB), ("response_format", "json")):
            partes.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (b, k, v)).encode())
        partes.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.%s\"\r\nContent-Type: %s\r\n\r\n"
                       % (b, ext, mime or "audio/ogg")).encode() + audio_bytes + b"\r\n")
        partes.append(("--%s--\r\n" % b).encode())
        req = urllib.request.Request("https://api.openai.com/v1/audio/transcriptions", data=b"".join(partes), method="POST",
                                     headers={"Authorization": "Bearer " + key, "Content-Type": "multipart/form-data; boundary=" + b})
        with urllib.request.urlopen(req, timeout=120) as r:
            return (json.loads(r.read().decode("utf-8", "ignore")) or {}).get("text") or ""
    try:
        return chamar(MODELO)
    except urllib.error.HTTPError as e:
        if e.code in (400, 404) and MODELO != "whisper-1":          # modelo indisponivel/descontinuado: cai no whisper-1
            return chamar("whisper-1")
        raise

def transcrever(cid, mid):
    """(texto, origem) ou (None, motivo)."""
    import calib_semana as _cs
    it, err = _cs._achar_item(cid, mid, max_paginas=3)
    if not it or not it.get("providerMessageId"):
        return None, "msg_nao_achada"
    if (it.get("audioTextContent") or "").strip():
        return it["audioTextContent"], "ce"
    pid = urllib.parse.quote(str(it["providerMessageId"]), safe="")
    fd = it.get("fileData")
    if not fd:
        st0, js0 = _cs._cc_post("/message/download-image/" + pid)
        if st0 == 410:
            return None, "expirado"
        fd = (js0 or {}).get("fileData") if isinstance(js0, dict) else None
    prov = provedor()
    if prov == "openai" and fd:
        with urllib.request.urlopen(urllib.request.Request(fd, headers={"User-Agent": "Mozilla/5.0"}), timeout=60) as r:
            dados, mime = r.read(25 * 1024 * 1024), r.headers.get("Content-Type")
        txt = _openai(dados, mime)
        del dados
        return (txt, "openai") if txt else (None, "openai_vazio")
    st, js = _cs._cc_post("/message/transcribe", {"messageProviderId": it["providerMessageId"]})
    txt = (js or {}).get("audioTextContent") if isinstance(js, dict) else None
    if st in (200, 201) and txt:
        return txt, "ce"
    return None, "ce_%s_%s" % (st, ((js or {}).get("message") if isinstance(js, dict) else "")[:40])

def _worker():
    while True:
        ref, cid, mid = _Q.get()
        ST["fila"] = _Q.qsize()
        try:
            txt, origem = transcrever(cid, mid)
            if txt:
                ref.set({"transcricao": txt[:20000], "transcricao_origem": origem, "transcrito_em": _iso()}, merge=True)
                ST["feitos"] += 1; ST["por_provedor"][origem] = ST["por_provedor"].get(origem, 0) + 1
            elif origem == "expirado":
                ST["expirados"] += 1
            else:
                ST["erros"] += 1; ST["ultimo_erro"] = origem
        except Exception as e:
            ST["erros"] += 1; ST["ultimo_erro"] = repr(e)[:140]
        ST["ultimo_em"] = _iso(); ST["provedor"] = provedor()
        time.sleep(1.0)

def hook_novidades(ccs):
    """Chamado pelo coletor com as conversas que tiveram mensagem nova: enfileira os audios de hoje sem transcricao."""
    if not ON or not ccs:
        return
    import motor_cruzamento as _cruz
    db = _fw._get_db()
    hoje = dt.datetime.utcnow() - dt.timedelta(hours=3)
    meses = {hoje.strftime("%Y-%m"), (hoje - dt.timedelta(days=2)).strftime("%Y-%m")}
    lim = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    for c in ccs:
        try:
            ct = c.get("contact") or {}
            fk = _cruz._fone(ct.get("phone") or c.get("identifier"))
            cid = str(c.get("conversationId") or "")
            if not fk or not cid:
                continue
            ref = db.collection(os.environ.get("COLETOR_COLL_CONV", "escuta_conversas")).document(fk)
            for mes in meses:
                for m in list(ref.collection("msgs_" + mes).where("tipo", "in", list(_AUDIO)).stream()):
                    x = m.to_dict() or {}
                    if (x.get("transcricao") or "").strip() or str(x.get("data") or "")[:16] < lim:
                        continue
                    if m.reference.path in _VISTOS:
                        continue
                    _VISTOS.add(m.reference.path)
                    _Q.put((m.reference, str(x.get("conv") or cid), str(x.get("id"))))
        except Exception as e:
            ST["ultimo_erro"] = "hook: " + repr(e)[:100]
    ST["fila"] = _Q.qsize()

def iniciar():
    if not ON:
        print("[transcricao] desligada (TRANSCR_ON=0)", flush=True); return
    import coletor as _col
    if hook_novidades not in _col.NOVIDADE_HOOKS:
        _col.NOVIDADE_HOOKS.append(hook_novidades)
    threading.Thread(target=_worker, daemon=True).start()
    ST["provedor"] = provedor()
    try:
        _col.registrar_extra("transcricao", lambda: dict(ST))
    except Exception:
        pass
    print("[transcricao] ligada: audios novos -> %s" % ST["provedor"], flush=True)

def status():
    return dict(ST, provedor=provedor(), modelo=MODELO if provedor() == "openai" else "ce")
