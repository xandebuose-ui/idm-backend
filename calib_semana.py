# -*- coding: utf-8 -*-
"""
IDM - Calibracao do Jarbas, parte 2 (28/11/2026, aprovado pelo Xandao).

- teste_audio():  baixa alguns audios do banco pela CliniChat (recente e de outubro) e reporta SO status/tamanho/idade.
- backfill:       recria AS CEGAS a sugestao que o Jarbas teria dado em cada "vez da lead" (le a conversa so ate a
                  mensagem da lead, sem a etapa atual do CRM). Grava em jarbas_sugestoes com origem='backfill'.
                  Modo 'sync' (previa rapida) ou 'lote' (Batch API, metade do preco). Teto de custo proprio.
- resumo(ini,fim): resumo semanal (decisoes primeiro, erros em reais, tendencia, ate 3 propostas, pauta por vendedora).
                  Numeros por codigo; 1 chamada ao Sonnet para a parte qualitativa. Grava em jarbas_calibracao/{ini}.
- previa:         1x, ao subir: teste de audio + backfill 7 dias (sync) + resumo -> WhatsApp do Xandao.

O cerebro NUNCA e alterado aqui.
"""
import os, re, json, time, threading, datetime as dt
from collections import Counter, defaultdict

import firebase_writer as _fw
import calibracao as _c

COLL_SUG = _c.COLL_SUG
COLL_RES = "jarbas_calibracao"
VERSAO = "v3"          # 28/11 21h: v1 da previa/lote saiu com tool_choice recusado -> refaz
MODELO = os.environ.get("JARBAS_MODEL", "claude-sonnet-5-5")
TETO_PREVIA_USD = float(os.environ.get("CALIB_TETO_PREVIA_USD", "5"))
TETO_LOTE_USD = float(os.environ.get("CALIB_TETO_BACKFILL_USD", "15"))
MAX_PREVIA = int(os.environ.get("CALIB_MAX_PREVIA", "320"))
PRECO = {"in": 2.0, "out": 10.0, "cache_r": 0.10, "cache_w": 2.50}      # US$/milhao (Sonnet 5.5, nov/2026)
FORA = ("fornecedor_parceiro", "teste_interno", "equipe_interna", "spam", "sem_telefone")
_AUDIO = ("audio", "ptt", "voice")
_MARCA = {"audio": "[audio]", "ptt": "[audio]", "voice": "[audio]", "image": "[imagem]", "photo": "[imagem]",
          "video": "[video]", "document": "[arquivo]", "file": "[arquivo]", "sticker": "[figurinha]"}

ST = {"teste_audio": None, "previa": {"estado": None}, "backfill": {"estado": None}, "resumo": {"ultimo": None, "erro": None}}


def _db():
    return _fw._get_db()

def _utc():
    return dt.datetime.now(dt.timezone.utc)

def _sem_travessao(s):
    return re.sub(r"\s*[—–]\s*", ", ", s or "")


# ================================================================ teste de audio (sem PII)
def _url_midia(item):
    fm = item.get("fileMeta") if isinstance(item.get("fileMeta"), dict) else {}
    if isinstance(fm.get("url"), str) and fm["url"].lower().startswith("http"):
        return fm["url"], "fileMeta.url"
    for k in ("content", "fileUrl", "mediaUrl", "url", "file", "media", "attachmentUrl", "link"):
        v = item.get(k)
        if isinstance(v, dict):
            v = v.get("url") or v.get("link")
        if isinstance(v, str) and v.strip().lower().startswith("http"):
            return v.strip(), k
    for k, v in item.items():
        if isinstance(v, str) and v.lower().startswith("http") and any(x in v.lower() for x in (".ogg", ".mp3", ".opus", ".m4a", "audio", "media", "file")):
            return v, k
    return None, None

def _achar_item(cid, mid, max_paginas=12):
    import coletor as _col
    for p in range(max_paginas):
        items, total, err = _col._pagina_msgs(cid, p * 100, p * 100 + 100, "DESC")
        if err or not items:
            return None, err or "nao_achou"
        for it in items:
            if str(it.get("id")) == str(mid):
                return it, None
        if total is not None and (p + 1) * 100 >= total:
            break
    return None, "nao_achou"

def baixar_audio(cid, mid, limite_bytes=25 * 1024 * 1024):
    """(bytes, info) do audio da mensagem, pedindo de novo a CliniChat. O arquivo fica so em memoria."""
    import urllib.request, urllib.error
    it, err = _achar_item(cid, mid)
    if not it:
        return None, {"erro": err}
    url, campo = _url_midia(it)
    import urllib.parse as _up
    _fm = it.get("fileMeta") if isinstance(it.get("fileMeta"), dict) else {}
    info = {"campo": campo, "host": (_up.urlparse(url).netloc if url else None), "mime": _fm.get("mime"), "size_meta": _fm.get("size"),
            "chaves": sorted(k for k in it.keys())[:30], "tipo": it.get("type"),
            "tem_transcricao_ce": bool((it.get("audioTextContent") or "").strip())}
    if not url:
        return None, dict(info, erro="sem_url")
    tok = _fw.get_token()
    for auth in (False, True):
        hdr = {"User-Agent": "Mozilla/5.0"}
        if auth and tok:
            hdr["Authorization"] = "Bearer " + tok
        try:
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=40) as r:
                data = r.read(limite_bytes + 1)
                info.update({"status": r.status, "ctype": r.headers.get("Content-Type"), "bytes": len(data), "com_auth": auth})
                return data, info
        except urllib.error.HTTPError as e:
            info.update({"status": e.code, "com_auth": auth})
        except Exception as e:
            info.update({"erro": repr(e)[:80], "com_auth": auth})
    return None, info

def _audios_no_banco(n_recentes=3, n_antigos=3):
    db = _db()
    rec, ant = [], []
    for d in db.collection(os.environ.get("COLETOR_COLL_CONV", "escuta_conversas")).stream():
        for mes, alvo, n in (("2026-11", rec, n_recentes), ("2026-10", ant, n_antigos)):
            if len(alvo) >= n:
                continue
            try:
                for m in d.reference.collection("msgs_" + mes).where("tipo", "in", list(_AUDIO)).limit(1).stream():
                    x = m.to_dict() or {}
                    alvo.append({"cid": x.get("conv"), "mid": x.get("id"), "data": x.get("data"),
                                 "tem_transcricao_banco": bool((x.get("transcricao") or "").strip())})
            except Exception:
                pass
        if len(rec) >= n_recentes and len(ant) >= n_antigos:
            break
    return rec + ant

def _mascara(v):
    if not isinstance(v, str):
        return type(v).__name__
    return re.sub(r"[A-Za-z]", "a", re.sub(r"[0-9]", "9", v))[:160]

_CANDS = ("{c}/{p}", "{c}/file/{p}", "{c}/files/{p}", "{c}/storage/{p}", "{c}/upload/{p}", "{c}/uploads/{p}",
          "{c}/media/{p}", "{c}/file?path={q}", "{c}/files/download?path={q}", "{c}/storage/signed-url?path={q}",
          "{c}/conversation/file/{p}", "{c}/message/file/{p}", "{c}/conversation/messages/file?filePath={q}")

_CANDS_MID = ("{c}/media/{m}", "{c}/whatsapp/media/{m}", "{c}/conversation/media/{m}", "{c}/message/media/{m}",
              "{c}/messages/media/{m}", "{c}/media/download/{m}", "{c}/file/download/{m}", "{c}/attachment/{m}",
              "{c}/conversation/messages/media/{m}", "{c}/conversation/messages/{i}/media", "{c}/message/{i}/media",
              "{c}/message/{i}/file", "{c}/conversation/messages/download/{i}", "{c}/media/message/{i}")

def sonda_media(n=1):
    import urllib.request, urllib.error, motor_cruzamento as _cruz
    tok = _fw.get_token(); out = []
    for a in _audios_no_banco(1, 0)[:n]:
        it, err = _achar_item(a["cid"], a["mid"])
        if not it:
            out.append({"erro": err}); continue
        fm = it.get("fileMeta") or {}
        mid_meta = fm.get("mediaId")
        r = {"mediaId_formato": _mascara(str(mid_meta)), "tentativas": []}
        for x in _CANDS_MID:
            u = x.format(c=_cruz.CLINI, m=mid_meta, i=it.get("id"))
            st = ct = nb = None
            try:
                req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0", "Authorization": "Bearer " + (tok or "")})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    st, ct = resp.status, resp.headers.get("Content-Type"); nb = len(resp.read(3000000))
            except urllib.error.HTTPError as e:
                st = e.code
            except Exception as e:
                st = repr(e)[:40]
            r["tentativas"].append({"modelo": x, "status": st, "ctype": ct, "bytes": nb})
        out.append(r)
    ST["sonda_media"] = {"em": _c._iso(), "r": out}
    return ST["sonda_media"]

def sonda_audio(n=2):
    """Descobre como a CliniChat serve o arquivo do audio (filePath). Reporta so formato e status, sem dado."""
    import urllib.request, urllib.error, urllib.parse, motor_cruzamento as _cruz
    tok = _fw.get_token()
    out = []
    for a in _audios_no_banco(1, 1)[:n]:
        it, err = _achar_item(a["cid"], a["mid"])
        if not it:
            out.append({"erro": err}); continue
        fp = it.get("filePath"); fm = it.get("fileMeta") or {}
        r = {"filePath_formato": _mascara(fp), "fileMeta_chaves": sorted(fm.keys()) if isinstance(fm, dict) else _mascara(fm),
             "fileMeta_mime": (fm.get("mimetype") or fm.get("mimeType") or fm.get("type")) if isinstance(fm, dict) else None,
             "content_formato": _mascara(it.get("content")), "thumb_formato": _mascara(it.get("fileThumbnail")), "tentativas": []}
        if isinstance(fp, str) and fp:
            if fp.lower().startswith("http"):
                urls = [fp]
            else:
                urls = [x.format(c=_cruz.CLINI, p=fp.lstrip("/"), q=urllib.parse.quote(fp, safe="")) for x in _CANDS]
            for u in urls:
                for auth in (True, False):
                    hdr = {"User-Agent": "Mozilla/5.0"}
                    if auth and tok:
                        hdr["Authorization"] = "Bearer " + tok
                    st = ct = n_b = None
                    try:
                        with urllib.request.urlopen(urllib.request.Request(u, headers=hdr), timeout=20) as resp:
                            st, ct = resp.status, resp.headers.get("Content-Type"); n_b = len(resp.read(2000000))
                    except urllib.error.HTTPError as e:
                        st = e.code
                    except Exception as e:
                        st = repr(e)[:50]
                    r["tentativas"].append({"modelo": _mascara(u.replace(fp, "<P>").replace(urllib.parse.quote(fp, safe=""), "<P>")),
                                            "auth": auth, "status": st, "ctype": ct, "bytes": n_b})
                    if st == 200 and n_b and n_b > 1000 and "json" not in str(ct):
                        break
        out.append(r)
    ST["sonda_audio"] = {"em": _c._iso(), "r": out}
    return ST["sonda_audio"]

def _cc_post(path, body=None):
    import urllib.request, urllib.error, motor_cruzamento as _cruz
    tok = _fw.get_token()
    req = urllib.request.Request(_cruz.CLINI + path, data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + (tok or ""), "Content-Type": "application/json",
                                          "Accept": "application/json", "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.status, json.loads(r.read().decode("utf-8", "ignore") or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "ignore") or "{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        return repr(e)[:60], {}

def teste_rotas_ce(transcrever=True):
    """28/11: testa message/download-image (baixa a midia para o storage do CE) e message/transcribe. So status e tamanhos."""
    import urllib.request, urllib.parse as _up
    out = []
    for a in _audios_no_banco(1, 1):
        it, err = _achar_item(a["cid"], a["mid"])
        t = _c._parse(a.get("data"))
        r = {"idade_dias": round((_utc() - t).total_seconds() / 86400.0, 1) if t else None, "erro_item": err}
        pid = (it or {}).get("providerMessageId")
        r["tem_provider_id"] = bool(pid)
        if pid:
            st, js = _cc_post("/message/download-image/" + _up.quote(str(pid), safe=""))
            fd = (js or {}).get("fileData") if isinstance(js, dict) else None
            r["download"] = {"status": st, "tem_fileData": bool(fd), "host": _up.urlparse(fd).netloc if fd else None,
                             "chaves": sorted(js.keys())[:25] if isinstance(js, dict) else None,
                             "msg_erro": (js or {}).get("message") if isinstance(js, dict) else None}
            if fd:
                try:
                    with urllib.request.urlopen(urllib.request.Request(fd, headers={"User-Agent": "Mozilla/5.0"}), timeout=40) as resp:
                        r["arquivo"] = {"status": resp.status, "ctype": resp.headers.get("Content-Type"), "bytes": len(resp.read())}
                except Exception as e:
                    r["arquivo"] = {"erro": repr(e)[:80]}
            if transcrever and (r["idade_dias"] or 99) < 25:
                st2, js2 = _cc_post("/message/transcribe", {"messageProviderId": pid})
                txt = ""
                if isinstance(js2, dict):
                    txt = js2.get("audioTextContent") or js2.get("transcription") or js2.get("text") or ""
                r["transcribe"] = {"status": st2, "tam_texto": len(txt or ""), "chaves": sorted(js2.keys())[:25] if isinstance(js2, dict) else None,
                                   "msg_erro": js2.get("message") if isinstance(js2, dict) else None}
        out.append(r)
    ST["teste_rotas_ce"] = {"em": _c._iso(), "r": out}
    return ST["teste_rotas_ce"]

def resgatar_audios(dias=30, pausa=0.8):
    """28/11 (aprovado pelo Xandao): transcreve pelo CE (message/transcribe) todos os audios dos ultimos `dias`
    que ainda estao sem transcricao no banco. Grava o texto em `transcricao` da propria mensagem. Arquivo nunca e guardado.
    Para sozinho se o CE recusar (credito/permissao) ou se houver 8 erros seguidos. Idempotente."""
    import coletor as _col
    db = _db()
    R = ST.setdefault("resgate_audio", {})
    R.update({"versao": 3, "estado": "levantando", "inicio": _c._iso(), "feitos": 0, "erros": 0, "expirados": 0, "pulados": 0, "alvos": 0})
    corte = _utc() - dt.timedelta(days=dias)
    meses = sorted({corte.strftime("%Y-%m"), _utc().strftime("%Y-%m")})
    alvos = defaultdict(list)                        # cid -> [(ref, mid)]
    refs = [d.reference for d in db.collection(os.environ.get("COLETOR_COLL_CONV", "escuta_conversas")).select([]).stream()]
    R["conversas_banco"] = len(refs)
    for dref in refs:
        for mes in meses:
            try:
                for m in list(dref.collection("msgs_" + mes).where("tipo", "in", list(_AUDIO)).stream()):
                    x = m.to_dict() or {}
                    t = _c._parse(x.get("data"))
                    if not t or t < corte or (x.get("transcricao") or "").strip():
                        continue
                    alvos[str(x.get("conv"))].append((m.reference, str(x.get("id"))))
            except Exception:
                pass
    R["alvos"] = sum(len(v) for v in alvos.values()); R["conversas"] = len(alvos); R["estado"] = "transcrevendo"
    seguidos = 0
    for cid, lst in alvos.items():
        ids = {mid for _, mid in lst}
        mapa = {}
        for p in range(15):                          # paginas DESC ate achar todos
            items, total, err = _col._pagina_msgs(cid, p * 100, p * 100 + 100, "DESC")
            if err or not items:
                break
            for it in items:
                if str(it.get("id")) in ids:
                    mapa[str(it.get("id"))] = it
            if len(mapa) >= len(ids) or (total is not None and (p + 1) * 100 >= total):
                break
        for ref, mid in lst:
            it = mapa.get(mid)
            if not it or not it.get("providerMessageId"):
                R["pulados"] += 1; continue
            if (it.get("audioTextContent") or "").strip():
                ref.set({"transcricao": it["audioTextContent"][:20000], "transcricao_origem": "ce"}, merge=True)
                R["feitos"] += 1; continue
            if not it.get("fileData"):          # o CE so transcreve depois de baixar a midia para o storage dele
                import urllib.parse as _up
                st0, js0 = _cc_post("/message/download-image/" + _up.quote(str(it["providerMessageId"]), safe=""))
                if st0 == 410:
                    R["expirados"] += 1; seguidos = 0; time.sleep(pausa); continue
                if st0 not in (200, 201):
                    msg0 = (js0 or {}).get("message") if isinstance(js0, dict) else None
                    R["ultimo_erro"] = {"etapa": "download", "status": st0, "msg": msg0}
                    if st0 in (401, 402, 403):
                        R["estado"] = "parado"; R["motivo"] = "CE recusou o download (%s)" % st0
                        _salvar_resgate(R); return dict(R)
                    R.setdefault("download_falhou", Counter())[str(msg0)[:40]] += 1
                    # 'Invalid URL': a midia pode ja estar no storage do CE; tenta transcrever direto
            st, js = _cc_post("/message/transcribe", {"messageProviderId": it["providerMessageId"]})
            txt = (js or {}).get("audioTextContent") if isinstance(js, dict) else None
            if st in (200, 201) and txt:
                ref.set({"transcricao": txt[:20000], "transcricao_origem": "ce", "transcrito_em": _c._iso()}, merge=True)
                R["feitos"] += 1; seguidos = 0
            elif st == 410:
                R["expirados"] += 1; seguidos = 0
            else:
                R["erros"] += 1; seguidos += 1
                R["ultimo_erro"] = {"status": st, "msg": ((js or {}).get("message") if isinstance(js, dict) else None)}
                if st in (401, 402, 403) or seguidos >= 25:
                    R["estado"] = "parado"; R["motivo"] = "CE recusou (%s)" % st
                    _salvar_resgate(R); return dict(R)
            if (R["feitos"] + R["erros"]) % 20 == 0:
                _salvar_resgate(R)
            time.sleep(pausa)
    R["estado"] = "concluido"; R["fim"] = _c._iso()
    _salvar_resgate(R)
    return dict(R)

def _salvar_resgate(R):
    try:
        _db().collection(_c.COLL_EST).document("resgate_audio").set(json.loads(json.dumps(dict(R, atualizado=_c._iso()), default=str)), merge=True)
    except Exception:
        pass

def _resgate_job():
    try:
        d = _db().collection(_c.COLL_EST).document("resgate_audio").get().to_dict() or {}
        if d.get("estado") in ("concluido", "parado") and d.get("versao") == 3:
            ST["resgate_audio"] = d; return
        time.sleep(20)
        resgatar_audios()
    except Exception as e:
        ST.setdefault("resgate_audio", {}).update({"estado": "erro", "erro": repr(e)[:160]})

def diag_audio_invalido(n=4):
    """28/11: por que alguns audios dao 'Invalid URL' no download do CE. So formato, sem dado."""
    import urllib.parse as _up
    db = _db(); out = []
    corte = _utc() - dt.timedelta(days=20)
    for d in db.collection(os.environ.get("COLETOR_COLL_CONV", "escuta_conversas")).select([]).limit(400).stream():
        if len(out) >= n:
            break
        for m in list(d.reference.collection("msgs_" + _utc().strftime("%Y-%m")).where("tipo", "in", list(_AUDIO)).limit(5).stream()):
            x = m.to_dict() or {}
            t = _c._parse(x.get("data"))
            if not t or t < corte or (x.get("transcricao") or "").strip():
                continue
            it, err = _achar_item(x.get("conv"), x.get("id"), max_paginas=4)
            if not it or it.get("fileData"):
                continue
            st0, js0 = _cc_post("/message/download-image/" + _up.quote(str(it.get("providerMessageId")), safe=""))
            if st0 in (200, 201, 410):
                continue
            fm = it.get("fileMeta") if isinstance(it.get("fileMeta"), dict) else {}
            out.append({"de": x.get("de"), "remetente_eh_equipe": x.get("de") == "equipe", "idade_dias": round((_utc() - t).total_seconds() / 86400, 1),
                        "status": st0, "msg": (js0 or {}).get("message") if isinstance(js0, dict) else None,
                        "url_host": _up.urlparse(fm.get("url") or "").netloc or None, "url_formato": _mascara(fm.get("url"))[:60],
                        "filePath": _mascara(it.get("filePath")), "origin": _mascara(str(it.get("origin"))),
                        "fileMeta_vals": {k: (type(v).__name__ if not isinstance(v, (str, int)) or k in ("name", "title", "description") else (v if k in ("mime", "extension", "size", "originalAttachmentType") else _mascara(str(v))[:30])) for k, v in fm.items()}})
            if len(out) >= n:
                break
    ST["diag_audio"] = {"em": _c._iso(), "r": out}
    return ST["diag_audio"]

def teste_audio():
    out = []
    for a in _audios_no_banco():
        data, info = baixar_audio(a["cid"], a["mid"])
        idade = None
        t = _c._parse(a.get("data"))
        if t:
            idade = round((_utc() - t).total_seconds() / 86400.0, 1)
        out.append({"idade_dias": idade, "baixou": bool(data), "tem_transcricao_banco": a["tem_transcricao_banco"],
                    **{k: info.get(k) for k in ("status", "ctype", "bytes", "campo", "host", "mime", "size_meta", "com_auth", "erro", "tipo", "tem_transcricao_ce")}})
    ST["teste_audio"] = {"em": _c._iso(), "resultados": out,
                         "ok_recente": any(x["baixou"] for x in out if (x["idade_dias"] or 0) < 25),
                         "ok_antigo": any(x["baixou"] for x in out if (x["idade_dias"] or 0) >= 25)}
    try:
        _db().collection(_c.COLL_EST).document("teste_audio").set(ST["teste_audio"])
    except Exception:
        pass
    return ST["teste_audio"]


# ================================================================ backfill
def _leads():
    out = {}
    for d in _db().collection("escuta_leads").stream():
        l = d.to_dict() or {}
        f = l.get("fone") or d.id
        if not f or l.get("tipo_contato") in FORA or l.get("identidade") == "cliente" or l.get("interno"):
            continue
        out[f] = l
    return out

def _linha(m):
    t = (m.get("texto") or "").strip()
    if not t and (m.get("transcricao") or "").strip():
        t = "[audio transcrito] " + m["transcricao"].strip()
    if not t and m.get("midia"):
        t = _MARCA.get((m.get("tipo") or "").lower(), "[midia]")
    if not t:
        return None
    return "%s: %s" % ("Cliente" if m.get("de") == "lead" else "Atendente", t[:1500])

def turnos(fone, ini, fim):
    """Vezes da lead (bloco de mensagens da lead seguido de equipe ou fim) com fim em [ini, fim)."""
    ms = [m for m in _c._msgs_fone(fone, ini - dt.timedelta(days=60)) if m.get("de") in ("lead", "equipe")]
    out = []
    for i, m in enumerate(ms):
        if m.get("de") != "lead":
            continue
        nxt = ms[i + 1] if i + 1 < len(ms) else None
        if nxt is not None and nxt.get("de") == "lead" and str(nxt.get("conv")) == str(m.get("conv")):
            continue
        if not (ini <= m["_t"] < fim):
            continue
        linhas = [x for x in (_linha(y) for y in ms[:i + 1] if str(y.get("conv")) == str(m.get("conv"))) if x]
        if linhas:
            out.append({"cid": str(m.get("conv")), "t": m["_t"], "linhas": linhas[-60:]})
    return out

_SCHEMA = {"type": "object", "properties": {
    "temperatura": {"type": "string", "enum": ["quente", "morno", "frio", "cross_sell", "operacional"]},
    "diagnostico": {"type": "string"}, "conducao": {"type": "string"}, "mensagem": {"type": "string"}},
    "required": ["temperatura", "diagnostico", "conducao", "mensagem"]}

def _params(tr, nome):
    import jarbas as _jb
    user = ("Contexto do lead:\n" + ("Nome: %s" % nome if nome else "(sem metadados)") +
            "\n\nConversa real (ordem cronologica):\n" + "\n".join(tr["linhas"]))
    return dict(model=MODELO, max_tokens=1400,
                system=[{"type": "text", "text": _jb._system_analise(), "cache_control": {"type": "ephemeral"}}],
                tools=[{"name": "analise", "description": "Registra o resultado no formato exigido. Use SEMPRE esta ferramenta.",
                        "input_schema": _SCHEMA}],
                tool_choice={"type": "auto"},          # Sonnet 5.5 recusa tool_choice=tool (visto em 28/11)
                messages=[{"role": "user", "content": user + "\n\nResponda usando a ferramenta 'analise'."}])

def _custo(u):
    if u is None:
        return 0.0
    g = lambda k: float(getattr(u, k, 0) or 0)
    return (g("input_tokens") * PRECO["in"] + g("output_tokens") * PRECO["out"] +
            g("cache_read_input_tokens") * PRECO["cache_r"] + g("cache_creation_input_tokens") * PRECO["cache_w"]) / 1e6

def _extrair(msg):
    for b in msg.content:
        if getattr(b, "type", None) == "tool_use" and isinstance(getattr(b, "input", None), dict):
            return {k: str(b.input.get(k, "")).strip() for k in ("temperatura", "diagnostico", "conducao", "mensagem")}
    try:
        import jarbas as _jb
        j = _jb._parse_json("".join(getattr(b, "text", "") for b in msg.content))
        return {k: str(j.get(k, "")).strip() for k in ("temperatura", "diagnostico", "conducao", "mensagem")}
    except Exception:
        return None

def _sid_bf(cid, t):
    return "bf_%s_%s" % (cid, t.strftime("%Y%m%d%H%M%S"))

def _gravar_bf(fone, lead, tr, an, custo):
    db = _db()
    sid = _sid_bf(tr["cid"], tr["t"])
    db.collection(COLL_SUG).document(sid).set({
        "sid": sid, "conv": tr["cid"], "fone": fone, "nome": lead.get("nome"), "origem": "backfill",
        "last_date": _c._iso(tr["t"]), "sugerido_em": _c._iso(tr["t"]),
        "sugerido_dia": _c._sp(tr["t"]).date().isoformat(),
        "texto": an.get("mensagem"), "diagnostico": an.get("diagnostico"), "conducao": an.get("conducao"),
        "temperatura": an.get("temperatura"), "pipeline_antes": None, "estagio_antes": None,
        "modelo": MODELO, "cerebro": _c._versao(), "aberturas": [], "copias": [], "status": "aguardando",
        "custo_usd": round(custo, 5), "gerado_em": _c._iso()})

def _existentes(prefixo="bf_"):
    try:
        return {d.id for d in _db().collection(COLL_SUG).where("origem", "==", "backfill").select([]).stream()}
    except Exception:
        return set()

def _candidatos(ini, fim, maximo=None):
    leads = _leads()
    feitos = _existentes()
    cand = []
    for f, l in leads.items():
        try:
            for tr in turnos(f, ini, fim):
                if _sid_bf(tr["cid"], tr["t"]) not in feitos:
                    cand.append((f, l, tr))
        except Exception as e:
            print("[calib-bf] turnos erro:", repr(e)[:100], flush=True)
    cand.sort(key=lambda x: x[2]["t"], reverse=True)
    return cand[:maximo] if maximo else cand

def backfill_sync(ini, fim, teto_usd, maximo):
    import anthropic
    cli = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=2, timeout=60)
    cand = _candidatos(ini, fim, maximo)
    B = ST["backfill"]; B.update({"estado": "sync", "candidatos": len(cand), "feitos": 0, "custo_usd": 0.0, "erros": 0})
    for f, l, tr in cand:
        if B["custo_usd"] >= teto_usd:
            B["estado"] = "teto"; break
        try:
            msg = cli.messages.create(**_params(tr, l.get("nome")))
            an = _extrair(msg); cu = _custo(getattr(msg, "usage", None))
            B["custo_usd"] = round(B["custo_usd"] + cu, 4)
            if an and an.get("mensagem"):
                _gravar_bf(f, l, tr, an, cu); B["feitos"] += 1
        except Exception as e:
            B["erros"] += 1; B["ultimo_erro"] = repr(e)[:140]
        time.sleep(0.3)
    if B["estado"] == "sync":
        B["estado"] = "ok"
    return dict(B)

def backfill_lote_enviar(ini, fim, teto_usd=TETO_LOTE_USD, custo_medio=0.011):
    """Envia o resto do periodo pela Batch API (metade do preco). Corta pelo teto estimado."""
    import anthropic
    cli = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=2, timeout=120)
    cand = _candidatos(ini, fim)
    cabe = int(teto_usd / max(custo_medio * 0.5, 0.0005))
    cortados = max(0, len(cand) - cabe)
    cand = cand[:cabe]
    reqs, mapa = [], {}
    for f, l, tr in cand:
        cid_ = ("r%d" % len(reqs))
        reqs.append({"custom_id": cid_, "params": _params(tr, l.get("nome"))})
        mapa[cid_] = {"fone": f, "cid": tr["cid"], "t": _c._iso(tr["t"]), "nome": l.get("nome")}
    if not reqs:
        ST["backfill"].update({"estado": "nada_a_fazer"}); return {"ok": True, "n": 0}
    b = cli.messages.batches.create(requests=reqs)
    _db().collection(_c.COLL_EST).document("backfill_lote").set(
        {"batch_id": b.id, "enviado_em": _c._iso(), "n": len(reqs), "cortados_pelo_teto": cortados,
         "mapa": json.dumps(mapa), "estado": "enviado", "versao": VERSAO})
    ST["backfill"].update({"estado": "lote_enviado", "lote_n": len(reqs), "cortados": cortados})
    return {"ok": True, "batch_id": b.id, "n": len(reqs), "cortados": cortados}

def backfill_lote_coletar():
    import anthropic
    ref = _db().collection(_c.COLL_EST).document("backfill_lote")
    d = ref.get().to_dict() or {}
    if d.get("estado") != "enviado":
        return {"skip": d.get("estado")}
    cli = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=2, timeout=120)
    b = cli.messages.batches.retrieve(d["batch_id"])
    if b.processing_status != "ended":
        ST["backfill"].update({"estado": "lote_processando"}); return {"processando": True}
    mapa = json.loads(d.get("mapa") or "{}")
    leads = _leads()
    n = 0; custo = 0.0
    for r in cli.messages.batches.results(d["batch_id"]):
        if getattr(r.result, "type", None) != "succeeded":
            continue
        meta = mapa.get(r.custom_id)
        if not meta:
            continue
        an = _extrair(r.result.message); cu = _custo(getattr(r.result.message, "usage", None)) * 0.5
        custo += cu
        if an and an.get("mensagem"):
            tr = {"cid": meta["cid"], "t": _c._parse(meta["t"])}
            _gravar_bf(meta["fone"], leads.get(meta["fone"]) or {"nome": meta.get("nome")}, tr, an, cu); n += 1
    ref.set({"estado": "coletado", "gravados": n, "custo_usd": round(custo, 3), "coletado_em": _c._iso()}, merge=True)
    ST["backfill"].update({"estado": "lote_coletado", "lote_gravados": n, "lote_custo": round(custo, 3)})
    detectar_backfill()
    try:
        regen_com_audio()                        # as do lote foram geradas antes do resgate dos audios
    except Exception as e:
        ST["backfill"]["regen_erro"] = repr(e)[:120]
    return {"ok": True, "gravados": n, "custo_usd": round(custo, 3)}

def detectar_backfill(limite=3000):
    """Roda deteccao + resultado nas sugestoes do backfill agora (sem esperar o ciclo de 30 min)."""
    agora = _utc(); n = 0
    for d in _db().collection(COLL_SUG).where("origem", "==", "backfill").limit(limite).stream():
        s = d.to_dict() or {}
        try:
            upd = {}
            if s.get("status") == "aguardando":
                upd = _c._detectar(s, agora) or {}
                s.update(upd)
            if s.get("status") == "respondida":
                r = _c._resultado(s, agora)
                if r:
                    upd.update(r)
            if upd:
                d.reference.set(upd, merge=True); n += 1
        except Exception as e:
            print("[calib-bf] detectar erro:", repr(e)[:100], flush=True)
    return n


# ================================================================ refazer as sugestoes que tinham audio antes
def regen_com_audio(teto_usd=5.0):
    """Refaz SO as sugestoes do backfill cuja conversa tinha, antes do momento da sugestao, um audio que agora tem texto."""
    import anthropic
    cli = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=2, timeout=60)
    db = _db()
    G = ST.setdefault("regen_audio", {})
    G.update({"estado": "procurando", "refeitas": 0, "custo_usd": 0.0, "erros": 0, "inicio": _c._iso()})
    docs = [d for d in db.collection(COLL_SUG).where("origem", "==", "backfill").stream()]
    por_fone = defaultdict(list)
    for d in docs:
        x = d.to_dict() or {}
        if x.get("fone") and not x.get("audio_regen"):
            por_fone[x["fone"]].append((d.reference, x))
    G["candidatas"] = sum(len(v) for v in por_fone.values()); G["estado"] = "refazendo"
    for fone, lst in por_fone.items():
        t_min = min(_c._parse(x.get("last_date")) for _, x in lst if _c._parse(x.get("last_date")))
        ms = [m for m in _c._msgs_fone(fone, t_min - dt.timedelta(days=60)) if m.get("de") in ("lead", "equipe")]
        audios = [m for m in ms if (m.get("tipo") or "").lower() in _AUDIO and (m.get("transcricao") or "").strip()]
        if not audios:
            continue
        for ref, x in lst:
            t = _c._parse(x.get("last_date"))
            cid = str(x.get("conv"))
            if not t or not any(str(a.get("conv")) == cid and a["_t"] <= t for a in audios):
                continue
            if G["custo_usd"] >= teto_usd:
                G["estado"] = "teto"; return dict(G)
            linhas = [y for y in (_linha(m) for m in ms if str(m.get("conv")) == cid and m["_t"] <= t) if y][-60:]
            try:
                msg = cli.messages.create(**_params({"cid": cid, "t": t, "linhas": linhas}, x.get("nome")))
                an = _extrair(msg); cu = _custo(getattr(msg, "usage", None))
                G["custo_usd"] = round(G["custo_usd"] + cu, 4)
                if an and an.get("mensagem"):
                    ref.set({"texto": an["mensagem"], "diagnostico": an.get("diagnostico"), "conducao": an.get("conducao"),
                             "temperatura": an.get("temperatura"), "audio_regen": True, "regen_em": _c._iso(),
                             "status": "aguardando", "classe": None, "similaridade": None, "uso": None, "resultado": None,
                             "custo_usd": round(float(x.get("custo_usd") or 0) + cu, 5)}, merge=True)
                    G["refeitas"] += 1
            except Exception as e:
                G["erros"] += 1; G["ultimo_erro"] = repr(e)[:120]
            time.sleep(0.3)
    detectar_backfill()
    G["estado"] = "ok"; G["fim"] = _c._iso()
    return dict(G)

def _regen_job():
    ref = _db().collection(_c.COLL_EST).document("regen_audio")
    if (ref.get().to_dict() or {}).get("feito_v1"):
        return
    time.sleep(60)
    r = regen_com_audio()
    ref.set({"feito_v1": True, "r": json.loads(json.dumps(r, default=str))}, merge=True)


# ================================================================ aprovacao e versoes do cerebro
def listar():
    db = _db()
    sem = []
    for d in db.collection(COLL_RES).stream():
        x = d.to_dict() or {}
        sem.append({"semana": d.id, "gerado_em": x.get("gerado_em"), "previa": x.get("previa"), "texto": x.get("texto"),
                    "propostas": x.get("propostas") or []})
    sem.sort(key=lambda x: x["semana"], reverse=True)
    vers = []
    for d in db.collection("jarbas_cerebro").stream():
        if d.id == "ativo":
            continue
        x = d.to_dict() or {}
        vers.append({"versao": d.id, "criado_em": x.get("criado_em"), "por": x.get("por"),
                     "ajuste": (x.get("ajuste") or {}).get("titulo"), "semana": x.get("semana")})
    vers.sort(key=lambda v: int(re.sub(r"\D", "", v["versao"]) or 0))
    import jarbas as _jb
    return {"semanas": sem[:8], "versoes": [{"versao": "v1", "ajuste": "Cérebro original (arquivo)"}] + vers,
            "ativa": _jb.versao_ativa()}

def decidir(semana, i, acao, quem):
    import jarbas as _jb
    db = _db()
    ref = db.collection(COLL_RES).document(semana)
    doc = ref.get().to_dict() or {}
    props = doc.get("propostas") or []
    if not (0 <= i < len(props)):
        return {"ok": False, "erro": "proposta inexistente"}
    p = props[i]
    if p.get("status") in ("aprovada", "recusada"):
        return {"ok": False, "erro": "já decidida (%s)" % p.get("status")}
    p["status"] = "aprovada" if acao == "aprovar" else "recusada"
    p["decidido_por"] = quem; p["decidido_em"] = _c._iso()
    nova = None
    if acao == "aprovar":
        atual = _jb._cerebro()
        n = len([d for d in db.collection("jarbas_cerebro").stream() if d.id != "ativo"]) + 2
        nova = "v%d" % n
        cab = "## Ajustes aprovados pelo gestor (calibração semanal)"
        texto = atual if cab in atual else atual.rstrip() + "\n\n" + cab
        texto += "\n- %s (semana de %s)" % ((p.get("texto_para_cerebro") or p.get("o_que_muda") or "").strip(), semana)
        db.collection("jarbas_cerebro").document(nova).set({"texto": texto, "criado_em": _c._iso(), "por": quem, "semana": semana,
                                                            "base": _jb.versao_ativa(), "ajuste": {k: p.get(k) for k in ("titulo", "o_que_muda", "texto_para_cerebro")}})
        db.collection("jarbas_cerebro").document("ativo").set({"versao": nova, "em": _c._iso(), "por": quem})
        p["versao_criada"] = nova
        _jb.recarregar_cerebro()
    props[i] = p
    ref.set({"propostas": props}, merge=True)
    return {"ok": True, "status": p["status"], "versao": nova}

def ativar(versao, quem):
    import jarbas as _jb
    db = _db()
    if versao != "v1" and not db.collection("jarbas_cerebro").document(versao).get().exists:
        return {"ok": False, "erro": "versão inexistente"}
    db.collection("jarbas_cerebro").document("ativo").set({"versao": versao, "em": _c._iso(), "por": quem})
    _jb.recarregar_cerebro()
    return {"ok": True, "ativa": versao}

_CUSTO = {"t": 0.0, "d": {}}
def custo_erros():
    """{erro: (leads perdidos/esfriados, leads com o erro)} do resumo mais recente (cache 10 min). Para o selo do alinhamento."""
    if time.time() - _CUSTO["t"] < 600:
        return _CUSTO["d"]
    out = {}
    try:
        docs = sorted(_db().collection(COLL_RES).stream(), key=lambda d: d.id, reverse=True)
        if docs:
            for e in ((docs[0].to_dict() or {}).get("numeros") or {}).get("erros") or []:
                if e.get("k"):
                    v = (int(e.get("perdidos") or 0), int(e.get("leads") or 0))
                    out[e["k"]] = v
                    alias = {"retomada_fraca": "t_retomada_fraca", "sem_proximo_passo": "p_avaliacao"}.get(e["k"])
                    if alias:
                        out[alias] = v
    except Exception:
        pass
    _CUSTO.update({"t": time.time(), "d": out})
    return out


# ================================================================ propostas pelo WhatsApp (29/11, pedido do Xandao)
# Uma proposta por vez, sem numeros: ele responde SIM/NAO (ou APROVAR/RECUSAR, APROVADO/RECUSADO, S/N),
# recebe a confirmacao do que foi decidido e so entao chega a proxima.
_RX_SIM = re.compile(r"^\s*(aprovar|aprovado|aprovada|aprovo|aprova|sim|s)\s*[.!]*\s*$", re.I)
_RX_NAO = re.compile(r"^\s*(recusar|recusado|recusada|recuso|recusa|n[aã]o|n)\s*[.!]*\s*$", re.I)

def _pendentes(props):
    return [(i, p) for i, p in enumerate(props) if p.get("status") not in ("aprovada", "recusada")]

def texto_proposta(semana, props, i):
    p = props[i]
    pend = _pendentes(props)
    pos = [k for k, _ in pend].index(i) + 1 if i in [k for k, _ in pend] else 1
    L = ["🧠 *Proposta %d de %d para o cérebro do Jarbas*" % (pos, len(pend)), "",
         "*%s*" % p.get("titulo")]
    if p.get("caso_real"):
        L += ["", "📍 *Caso real:* %s%s" % (("%s (%s): " % (p.get("caso_lead"), p.get("caso_vendedora"))) if p.get("caso_lead") else "", p["caso_real"])]
    if p.get("antes"):
        L += ["", "*Hoje o Jarbas:* %s" % p["antes"]]
    if p.get("depois"):
        L += ["*Passa a:* %s" % p["depois"]]
    L += ["", "Responda *SIM* para aprovar ou *NÃO* para recusar."]
    return _sem_travessao("\n".join(L))

def _enviar_proxima(semana, props):
    import diario as _d
    db = _db()
    pend = _pendentes(props)
    est = db.collection(_c.COLL_EST).document("propostas_whats")
    if not pend:
        est.set({"semana": semana, "atual": None}, merge=True)
        return None
    i = pend[0][0]
    oks = [_d.enviar(t) for t in partes(texto_proposta(semana, props, i))]
    est.set({"semana": semana, "atual": i, "enviado_em": _c._iso()}, merge=True)
    return {"ok": all(o.get("ok") for o in oks), "indice": i}

def enviar_propostas(semana=None):
    db = _db()
    if not semana:
        docs = sorted(db.collection(COLL_RES).stream(), key=lambda d: d.id, reverse=True)
        if not docs:
            return {"ok": False, "erro": "sem resumo"}
        semana = docs[0].id
    doc = db.collection(COLL_RES).document(semana).get().to_dict() or {}
    r = _enviar_proxima(semana, doc.get("propostas") or [])
    return r or {"ok": True, "nada": "sem propostas pendentes"}

def hook_respostas(ccs):
    """Le a resposta do Xandao no WhatsApp e aplica na proposta que esta aguardando. Confirma e manda a proxima."""
    try:
        import diario as _d, motor_cruzamento as _cruz
        alvo = _d._norm(_d.DIARIO_FONE)
        if not any(_cruz._fone((c.get("contact") or {}).get("phone") or c.get("identifier")) == alvo for c in (ccs or [])):
            return
        db = _db()
        est_ref = db.collection(_c.COLL_EST).document("propostas_whats")
        est = est_ref.get().to_dict() or {}
        if est.get("atual") is None or not est.get("enviado_em"):
            return
        desde = max(est.get("ultimo_lido") or "", est["enviado_em"])
        ms = [m for m in _c._msgs_fone(alvo, _c._parse(desde) - dt.timedelta(seconds=1))
              if m.get("de") == "lead" and _c._iso(m["_t"]) > desde]
        if not ms:
            return
        est_ref.set({"ultimo_lido": _c._iso(ms[-1]["_t"])}, merge=True)
        semana = est.get("semana")
        for m in ms:
            txt = (m.get("texto") or "").strip()
            acao = "aprovar" if _RX_SIM.match(txt) else ("recusar" if _RX_NAO.match(txt) else None)
            if not acao:
                continue
            i = est.get("atual")
            doc = db.collection(COLL_RES).document(semana).get().to_dict() or {}
            props = doc.get("propostas") or []
            if i is None or not (0 <= i < len(props)):
                return
            titulo = props[i].get("titulo")
            r = decidir(semana, i, acao, "Xandão (WhatsApp)")
            if r.get("ok") and acao == "aprovar":
                conf = "✅ *Aprovada:* %s\nO Jarbas passa a usar a versão %s do cérebro em até 5 minutos." % (titulo, r.get("versao"))
            elif r.get("ok"):
                conf = "❌ *Recusada:* %s\nO cérebro do Jarbas não muda." % titulo
            else:
                conf = "⚠️ Não consegui registrar a decisão sobre \"%s\": %s" % (titulo, r.get("erro"))
            props = (db.collection(COLL_RES).document(semana).get().to_dict() or {}).get("propostas") or []
            pend = _pendentes(props)
            conf += "\n\n" + ("Próxima proposta abaixo." if pend else "Todas as propostas da semana foram decididas. 👍")
            _d.enviar(_sem_travessao(conf))
            r2 = _enviar_proxima(semana, props)
            if not r2:
                return
            est = est_ref.get().to_dict() or {}
            break                                   # uma decisao por resposta; a proxima vem na mensagem seguinte
    except Exception as e:
        ST.setdefault("respostas_whats", {})["erro"] = repr(e)[:140]


# ================================================================ resumo semanal
ERRO_TXT = {"p_preco": "Preço fechado antes da Avaliação", "p_avaliacao": "Sem convite para Avaliação com 2 horários",
            "p_outra_coisa": "Ofereceu outra coisa no lugar da Avaliação", "p_cidade": "Não perguntou cidade ou bairro",
            "p_origem": "Não perguntou a origem", "p_cirurgia": "Pós-op sem pergunta sobre a cirurgia",
            "p_truncada": "Mensagem com erro ou truncada", "p_tom": "Tom frio ou robótico", "p_info": "Informação incorreta"}

def _erros_lead(l):
    import relatorio_vendas as _rv
    ks = set()
    ia = l.get("ia") or {}
    for f in ia.get("abordagem_falhas") or []:
        k = _rv.FALHA_IA.get(f)
        if k:
            ks.add(k)
    cr = l.get("nota_criterios") or ia.get("criterios") or {}
    for crit, k in (("convidou_avaliacao_2_horarios", "p_avaliacao"), ("preco_em_faixa_e_avaliacao_define", "p_preco"),
                    ("perguntou_cidade_bairro", "p_cidade")):
        if cr.get(crit) == "nao":
            ks.add(k)
    return ks

def _situacao_hoje(fone):
    pz, est = _c.estagio_atual(fone)
    r = _c._rank(est)
    if r == -1:
        return "perdido", est
    if r >= 6:
        return "ganho", est
    if r >= 3:
        return "agendou", est
    return ("andamento" if est else "sem_oportunidade"), est

def _valor_orc_aberto(db, fone):
    tot = 0
    try:
        for d in db.collection("escuta_vendas").where("fone", "==", fone).limit(20).stream():
            v = d.to_dict() or {}
            if v.get("status") in ("open", "due", "lost") and "AGUARDANDO QUALIFICA" not in str(v.get("descricao") or "").upper():
                tot += int(v.get("valor_centavos") or 0)
    except Exception:
        pass
    return tot

def _r(c):
    return "R$ {:,.0f}".format(c / 100.0).replace(",", ".")

def _pct(a, b):
    return round(100.0 * a / b) if b else 0

def _seta(atual, ant):
    if ant is None:
        return ""
    if atual > ant:
        return " (↑ de %s)" % ant
    if atual < ant:
        return " (↓ de %s)" % ant
    return " (=)"

def numeros(ini_d, fim_d):
    db = _db()
    sug = [d.to_dict() or {} for d in db.collection(COLL_SUG).where("sugerido_dia", ">=", ini_d.isoformat())
           .where("sugerido_dia", "<=", fim_d.isoformat()).stream()]
    N = {"total": len(sug), "ao_vivo": sum(1 for s in sug if s.get("origem") != "backfill"),
         "backfill": sum(1 for s in sug if s.get("origem") == "backfill"), "classe": Counter(), "classe_vivo": Counter(), "por_v": {}}
    _GRP = {"igual": "parecida com a do Jarbas", "ajustou": "parecida com a do Jarbas", "diferente": "diferente da do Jarbas",
            "audio": "por áudio", "sem_envio": "sem resposta"}
    grupos = defaultdict(lambda: {"n": 0, "respondeu": 0, "medidos": 0})
    for s in sug:
        cl = s.get("classe") or ("aguardando" if s.get("status") == "aguardando" else "?")
        N["classe"][cl] += 1
        if s.get("origem") not in ("backfill",):
            N["classe_vivo"][cl] += 1
        v = s.get("vendedora")
        if v in _c.VENDEDORAS:
            P = N["por_v"].setdefault(v, {"respostas": 0, "copiou": 0, "abriu": 0, "nao_abriu": 0, "ao_vivo": 0})
            if s.get("uso") not in ("sem_envio", "antes_da_sugestao"):
                P["respostas"] += 1
            if s.get("origem") != "backfill" and s.get("uso") in ("copiou", "abriu", "nao_abriu"):
                P[s["uso"]] += 1; P["ao_vivo"] += 1
        res = s.get("resultado") or {}
        if res and cl in _GRP:
            g = grupos[_GRP[cl]]; g["n"] += 1; g["medidos"] += 1
            if res.get("respondeu"):
                g["respondeu"] += 1
    N["grupos"] = {k: dict(v, pct_respondeu=_pct(v["respondeu"], v["medidos"])) for k, v in grupos.items()}
    # erros por fatos objetivos, lendo a conversa inteira de cada lead (v4, 29/11)
    import calib_analise as _ca
    leads = _leads()
    fones = {s.get("fone") for s in sug if s.get("fone")}
    sit_cache = {}
    def _sit(f):
        if f not in sit_cache:
            sit_cache[f] = _situacao_hoje(f)
        return sit_cache[f]
    import anthropic
    _cli = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=2, timeout=180)
    _us = []
    erros, casos, convs, donos, rj = _ca.erros_semana(fones, leads, _sit, ini_d, fim_d, _utc(), lambda f: _valor_orc_aberto(db, f),
                                                      cli=_cli, modelo=MODELO, custo=_us)
    N["erros"] = erros
    N["julgamento"] = rj
    N["custo_julgamento_usd"] = round(sum(_custo(u) for u in _us), 2)
    N["_casos_erro"] = _ca.exemplos(casos)
    N["_convs"] = convs
    N["_donos"] = donos
    N["_leads"] = leads
    N["situacao"] = Counter(v[0] for v in sit_cache.values())
    # audios sem transcricao na semana
    sem_tr = tot_au = 0
    ini_t = dt.datetime.combine(ini_d, dt.time(3, 0), tzinfo=dt.timezone.utc)
    for f in fones:
        for m in _c._msgs_fone(f, ini_t):
            if (m.get("tipo") or "").lower() in _AUDIO:
                tot_au += 1
                if not (m.get("transcricao") or "").strip():
                    sem_tr += 1
    N["audios"] = {"total": tot_au, "sem_transcricao": sem_tr}
    N["custo_semana_usd"] = round(sum(float(s.get("custo_usd") or 0) for s in sug) + N.get("custo_julgamento_usd", 0), 2)
    N["sugs"] = sug
    return N

def _casos(sug, n=8):
    def caso(s):
        return {"vendedora": s.get("vendedora"), "lead": s.get("nome"), "sugestao_jarbas": (s.get("texto") or "")[:700],
                "resposta_vendedora": (s.get("resposta_texto") or "")[:700], "classe": s.get("classe"),
                "lead_respondeu_72h": (s.get("resultado") or {}).get("respondeu"),
                "situacao_hoje": (s.get("resultado") or {}).get("estagio_depois"), "diagnostico_jarbas": (s.get("diagnostico") or "")[:300]}
    med = [s for s in sug if s.get("resultado") and s.get("resposta_texto")]
    bons = [s for s in med if s["resultado"].get("respondeu") and _c._rank(s["resultado"].get("estagio_depois")) >= 3]
    ruins = [s for s in med if not s["resultado"].get("respondeu") or s["resultado"].get("perdido")]
    vend = [s for s in med if s.get("classe") == "diferente" and s["resultado"].get("respondeu")]
    jarb = [s for s in med if s.get("uso") == "copiou" and not s["resultado"].get("respondeu")]
    return {"avancaram": [caso(s) for s in bons[:n]], "morreram": [caso(s) for s in ruins[:n]],
            "vendedora_diferente_e_lead_respondeu": [caso(s) for s in vend[:n]], "copiou_jarbas_e_lead_sumiu": [caso(s) for s in jarb[:4]]}

_SCH_Q = {"type": "object", "properties": {
    "casos": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"}, "o_que_aconteceu": {"type": "string"}}, "required": ["id", "o_que_aconteceu"]}},
    "propostas": {"type": "array", "maxItems": 3, "items": {"type": "object", "properties": {
        "titulo": {"type": "string"}, "hoje_o_jarbas": {"type": "string"}, "passa_a": {"type": "string"},
        "caso_id": {"type": "string"}, "caso_real": {"type": "string"}, "texto_para_cerebro": {"type": "string"}},
        "required": ["titulo", "hoje_o_jarbas", "passa_a", "caso_id", "caso_real", "texto_para_cerebro"]}},
    "pauta": {"type": "object", "properties": {"julia": {"type": "string"}, "isadora": {"type": "string"}}},
    "funcionou": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
    "vendedora_melhor": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
    "falhas_jarbas": {"type": "array", "items": {"type": "string"}, "maxItems": 2}},
    "required": ["casos", "propostas", "pauta"]}

_SYS_Q = ("Voce e o analista comercial do Instituto Dayane Mafra (clinica de pos-operatorio e estetica em Barueri). "
          "Cada caso traz a CONVERSA COMPLETA de WhatsApp, do comeco ao fim. Leia a conversa INTEIRA de cada caso antes de "
          "escrever qualquer coisa sobre ele: nunca julgue por um trecho. "
          "Regras comerciais do dono: o padrao e conduzir para a Avaliacao (presencial ou online) com 2 horarios na mesma mensagem; "
          "entrada para garantir uma condicao so vale em situacao especial com prazo real (ex.: campanha com data); "
          "dar preco quando a lead pede, depois de criado o interesse, e correto e NAO e erro; lead quente que parou de responder "
          "pede nova tentativa no mesmo dia e, no dia seguinte, ligacao e audio (mensagem longa nao conta); quando uma vendedora "
          "folga, a outra assume os leads quentes dela. "
          "Tarefas: (1) para CADA caso, 'o_que_aconteceu' em no maximo 2 frases, contando a negociacao como ela foi (o que deu certo "
          "e onde travou), citando dia da semana e horario que aparecem na conversa. Nos casos de erro, a narrativa tem que bater "
          "com os 'fatos_medidos'; se a conversa mostrar que nao foi erro, diga isso. (2) ate 3 PROPOSTAS de ajuste em como o Jarbas "
          "escreve as sugestoes, cada uma apoiada em um caso real (caso_id) e sem contrariar as regras acima nem as 'regras_aprovadas'. "
          "'hoje_o_jarbas' e 'passa_a' em linguagem simples, como se explicasse para o dono no celular. Se nao houver proposta boa, "
          "devolva a lista vazia: proposta fraca e pior que nenhuma. (3) pauta do alinhamento: 1 caso real por vendedora, com o que "
          "conversar; coloque o caso na pauta de quem ATENDEU de fato (campo quem_atendeu_de_fato), nao da dona no CRM. "
          "Cite so fatos do periodo analisado. (4) o que funcionou, casos em que a vendedora foi melhor que o Jarbas e falhas do Jarbas, curtos. "
          "NUNCA escreva contagens, porcentagens ou valores: os numeros ja vao prontos no relatorio. Use so datas e horarios da conversa. "
          "REGRA FIRME: nenhuma proposta pode mandar convidar para a Avaliacao, oferecer horarios ou pedir entrada para lead "
          "que ainda nao foi aquecida e qualificada ou que nao respondeu a qualificacao; o convite so vem no ponto de decisao. "
          "Nunca cite os codigos dos casos (E1, A3 etc.) no texto: use o nome da lead. "
          "Portugues do Brasil, direto. NUNCA use travessao.")

def _montar_casos(N):
    import calib_analise as _ca
    convs, donos, leads = N["_convs"], N["_donos"], N["_leads"]
    nv = lambda v: _c.NOME_V.get(v, "Equipe")
    casos, usados = [], set()
    for k, cs in N["_casos_erro"].items():
        for c in cs:
            c["id"] = "E%d" % (len(casos) + 1)
            usados.add(c["fone"])
            casos.append({"id": c["id"], "tipo": "erro: " + _ca.ERRO_TXT[k], "lead": c["nome"], "vendedora": nv(c["vendedora"]),
                          "quem_atendeu_de_fato": nv(c.get("atendeu")) if c.get("atendeu") else "não identificado",
                          "julgamento": c.get("o_que_aconteceu"), "conversa_completa": _ca.conversa_txt(convs[c["fone"]])})
    med = [s for s in N["sugs"] if s.get("resultado") and s.get("resposta_texto") and s.get("fone") in convs]
    grupos = (("vendedora escreveu diferente do Jarbas e a lead respondeu",
               [s for s in med if s.get("classe") == "diferente" and s["resultado"].get("respondeu")], 4),
              ("vendedora seguiu o Jarbas e a lead sumiu",
               [s for s in med if s.get("classe") in ("igual", "ajustou") and not s["resultado"].get("respondeu")], 3),
              ("lead sumiu depois da resposta", [s for s in med if not s["resultado"].get("respondeu")], 3))
    for tipo, ss, lim in grupos:
        n = 0
        for s in ss:
            f = s["fone"]
            if f in usados or n >= lim:
                continue
            usados.add(f); n += 1
            casos.append({"id": "A%d" % (len(casos) + 1), "tipo": tipo, "lead": (leads.get(f) or {}).get("nome") or s.get("nome"),
                          "vendedora": nv(donos.get(f)), "momento": _ca.quando(_c._parse(s.get("last_date"))) if s.get("last_date") else None,
                          "sugestao_do_jarbas": s.get("texto"), "resposta_da_vendedora": s.get("resposta_texto"),
                          "conversa_completa": _ca.conversa_txt(convs[f])})
    return casos

def _regras_aprovadas():
    try:
        import jarbas as _jb
        t = _jb._cerebro()
        i = t.find("## Ajustes aprovados pelo gestor")
        return t[i:] if i >= 0 else ""
    except Exception:
        return ""

def _fatos_txt(k, f):
    """Plano B, se a IA falhar: descreve o caso so com os fatos medidos."""
    if k in ("sem_retomada", "cobertura"):
        import calib_analise as _ca
        t = _ca.quando(_c._parse(f["parou_em"]))
        d1 = dt.date.fromisoformat(f["dia_seguinte"]).strftime("%d/%m")
        s = "parou de responder %s; tentativas no mesmo dia: %d; no dia %s: %d mensagens%s." % (
            t, f.get("tentativas_mesmo_dia", 0), d1, f.get("tentativas_dia_seguinte", 0), ", com áudio" if f.get("audio_dia_seguinte") else ", sem áudio nem ligação")
        if k == "cobertura":
            s += " %s não trabalhou nesse dia e %s não assumiu." % (_c.NOME_V.get(f["ausente"]), _c.NOME_V.get(f["presente"]))
        return s
    return "respondeu à qualificação e não recebeu convite para a Avaliação com 2 horários."

def decisoes(N, Q):
    import calib_analise as _ca
    out = []
    for i, e in enumerate(N["erros"][:3]):
        k = e["k"]
        tit, frase, acao = _ca.DECISAO[k]
        pv = " · ".join("%s %d" % (_c.NOME_V.get(v, "sem responsável no CRM"), n) for v, n in sorted(e["por_v"].items(), key=lambda x: -x[1]))
        if e["perdidos"]:
            res = "%d %s perdida%s no CE%s." % (e["perdidos"], "dessas leads já está" if e["perdidos"] == 1 else "dessas leads já estão",
                                                 "" if e["perdidos"] == 1 else "s",
                                                 ((". O orçamento dela soma " if e["perdidos"] == 1 else ". Os orçamentos delas somam ") + _r(e["valor"])) if e["valor"] else "")
        else:
            res = "nenhuma está perdida no CE ainda; dá para recuperar."
        L = ["*%d. %s*" % (i + 1, tit),
             "*O que aconteceu:* %d das %d leads que chegaram ao ponto de decisão nesta semana %s." % (e["leads"], e.get("den") or e["leads"], frase),
             "*Dona no CRM:* %s." % pv,
             "*Resultado até agora:* %s" % res,
             "*Decisão:* %s" % acao,
             "*Quem acompanha:* você, no alinhamento das 10h30."]
        for c_ in (N["_casos_erro"].get(k) or [])[:1]:
            dona = _c.NOME_V.get(c_["responsavel"], "sem dona")
            at = _c.NOME_V.get(c_.get("atendeu"))
            quem = ("dona no CRM: %s · atendeu: %s" % (dona, at)) if at and at != dona else dona
            L.append("*Caso real:* %s (%s): %s" % (c_["nome"], quem, c_.get("o_que_aconteceu") or ""))
        out.append("\n".join(L))
    return out

def resumo(ini_d=None, fim_d=None, enviar=False, previa=False):
    hoje = _c._sp_now().date()
    if ini_d is None:
        fim_d = hoje - dt.timedelta(days=hoje.weekday() + 1)        # domingo passado
        ini_d = fim_d - dt.timedelta(days=6)
    try:
        N = numeros(ini_d, fim_d)
        ant_doc = _db().collection(COLL_RES).document((ini_d - dt.timedelta(days=7)).isoformat()).get().to_dict() or {}
        ant = ant_doc.get("numeros") or {}
        Q = {}
        payload = {}
        try:
            import anthropic
            cli = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=1, timeout=300)
            payload = {"periodo": [ini_d.isoformat(), fim_d.isoformat()], "regras_aprovadas": _regras_aprovadas(),
                       "casos": _montar_casos(N)}
            msg = cli.messages.create(model=MODELO, max_tokens=20000, system=_SYS_Q,
                                      tools=[{"name": "resumo", "description": "Registra o resumo.", "input_schema": _SCH_Q}],
                                      tool_choice={"type": "auto"},
                                      messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)[:260000]
                                                 + "\n\nResponda usando a ferramenta 'resumo'."}])
            for b in msg.content:
                if getattr(b, "type", None) == "tool_use":
                    Q = dict(b.input)
            ST["resumo"]["diag"] = {"stop": getattr(msg, "stop_reason", None),
                                    "blocos": [getattr(b, "type", None) for b in msg.content],
                                    "tam_texto": sum(len(getattr(b, "text", "") or "") for b in msg.content),
                                    "uso": {k: getattr(msg.usage, k, None) for k in ("input_tokens", "output_tokens")}}
            if not Q:
                import jarbas as _jb
                Q = _jb._parse_json("".join(getattr(b, "text", "") for b in msg.content))
            N["custo_semana_usd"] = round(N["custo_semana_usd"] + _custo(getattr(msg, "usage", None)), 2)
        except Exception as e:
            Q = {"erro": repr(e)[:140]}
        Q = _limpa_q(Q) if isinstance(Q, dict) else Q
        # proposta so entra se apoiada num caso real que a IA recebeu (conversa completa)
        ids = {c.get("id"): c for c in (payload.get("casos") or [])} if Q and not Q.get("erro") else {}
        props = []
        for p in (Q.get("propostas") or [])[:3]:
            p = dict(p)
            cs = ids.get(p.get("caso_id"))
            if not cs:
                continue
            p.update({"o_que_muda": p.get("passa_a"), "antes": p.get("hoje_o_jarbas"), "depois": p.get("passa_a"),
                      "caso_lead": cs.get("lead"), "caso_vendedora": cs.get("vendedora"), "status": "pendente"})
            props.append(p)
        N["decisoes_txt"] = decisoes(N, Q)
        texto = formatar(ini_d, fim_d, N, Q, props, ant, previa)
        doc = {"semana": ini_d.isoformat(), "fim": fim_d.isoformat(), "gerado_em": _c._iso(), "previa": previa,
               "numeros": {k: (dict(v) if isinstance(v, Counter) else v) for k, v in N.items() if k != "sugs" and not k.startswith("_")},
               "qualitativo": {k: v for k, v in Q.items() if k != "propostas"}, "propostas": props, "texto": texto}
        _db().collection(COLL_RES).document(ini_d.isoformat()).set(json.loads(json.dumps(doc, default=str)))
        ST["resumo"].update({"ultimo": _c._iso(), "erro": Q.get("erro"), "semana": ini_d.isoformat(), "n": N["total"]})
        if enviar and previa and Q.get("erro"):
            ST["resumo"]["envio"] = {"ok": False, "erro": "nao enviado: parte escrita falhou"}
            enviar = False
        if enviar:
            import diario as _d
            oks = [_d.enviar(t) for t in partes(texto)]
            ST["resumo"]["envio"] = {"ok": all(o.get("ok") for o in oks), "partes": len(oks),
                                     "erro": next((o.get("erro") for o in oks if not o.get("ok")), None)}
            if props and not previa:
                try:
                    ST["resumo"]["propostas_envio"] = enviar_propostas(ini_d.isoformat())
                except Exception as _ep:
                    ST["resumo"]["propostas_envio"] = {"erro": repr(_ep)[:100]}
        return {"ok": True, "semana": ini_d.isoformat(), "n": N["total"]}
    except Exception as e:
        ST["resumo"]["erro"] = repr(e)[:160]
        print("[calib-resumo] erro:", repr(e)[:160], flush=True)
        return {"ok": False, "erro": repr(e)[:160]}

def partes(texto, lim=3500):
    out, cur = [], ""
    for bloco in texto.split("\n\n"):
        add = ("\n\n" if cur else "") + bloco
        if cur and len(cur) + len(add) > lim:
            out.append(cur); cur = bloco
        else:
            cur += add
    if cur:
        out.append(cur)
    return out

_RX_CASO_PAR = re.compile(r"\b([Cc]aso)\s+[AE]\d{1,2}\b\s*\(([^)]+)\)")
_RX_ID_PAR = re.compile(r"\b[AE]\d{1,2}\b\s*\(([^)]+)\)")
_RX_CASO = re.compile(r"\b([Cc]aso)\s+[AE]\d{1,2}\b")
_RX_ID = re.compile(r"\s*\(?\b[AE]\d{1,2}\b\)?")

def _sem_ids(t):
    if not isinstance(t, str):
        return t
    t = _RX_CASO_PAR.sub(r"\1 de \2", t)
    t = _RX_ID_PAR.sub(r"\1", t)
    t = _RX_CASO.sub(r"\1", t)
    t = _RX_ID.sub("", t)
    return re.sub(r"\s{2,}", " ", t).replace(" :", ":").strip()

def _limpa_q(Q):
    for k, v in list(Q.items()):
        if isinstance(v, str):
            Q[k] = _sem_ids(v)
        elif isinstance(v, list):
            Q[k] = [(_sem_ids(x) if isinstance(x, str) else ({kk: (vv if kk in ("caso_id", "id") else _sem_ids(vv)) for kk, vv in x.items()} if isinstance(x, dict) else x)) for x in v]
        elif isinstance(v, dict):
            Q[k] = {kk: _sem_ids(vv) for kk, vv in v.items()}
    return Q

def formatar(ini_d, fim_d, N, Q, props, ant, previa):
    """v4 (29/11): decisoes com numero medido e caso real; linguagem simples; cabe no celular."""
    L = ["*IDM · Semana de %s a %s · Jarbas e vendas*%s" % (ini_d.strftime("%d/%m"), fim_d.strftime("%d/%m"), " (PRÉVIA)" if previa else "")]
    dec = N.get("decisoes_txt") or []
    if dec:
        L += ["", "🎯 *DECISÕES DA SEMANA*"]
        for d in dec:
            L += ["", d]
    else:
        L += ["", "🎯 Nenhuma falha confirmada nesta semana entre as leads que chegaram ao ponto de decisão."]
    L += ["", "📊 *NÚMEROS*"]
    jg = N.get("julgamento") or {}
    if jg:
        L.append("• Conversas lidas por inteiro: %d · chegaram ao ponto de decisão: %d" % (jg.get("candidatos", 0), jg.get("chegaram_ao_ponto", 0)))
        if jg.get("falhas_julgamento"):
            L.append("⚠️ %d conversas não puderam ser lidas pela IA" % jg["falhas_julgamento"])
    a_tot = ant.get("total")
    L.append("• Momentos em que a lead esperava resposta: %d%s" % (N["total"], _seta(N["total"], a_tot)))
    g = N["grupos"]
    if g:
        L.append("• A lead voltou a responder em até 3 dias quando a resposta foi: " + " · ".join(
            "%s %d%% (de %d)" % (k, x["pct_respondeu"], x["medidos"]) for k, x in g.items() if x["medidos"]))
    s = N["situacao"]
    if s:
        L.append("• Leads da semana hoje no CE: agendaram %d · compraram %d · em andamento %d · perdidas %d" % (
            s.get("agendou", 0), s.get("ganho", 0), s.get("andamento", 0) + s.get("sem_oportunidade", 0), s.get("perdido", 0)))
    for tit, k in (("✅ *O QUE FUNCIONOU*", "funcionou"), ("👩 *VENDEDORA MELHOR QUE O JARBAS*", "vendedora_melhor"),
                   ("🤖 *ONDE O JARBAS ERROU*", "falhas_jarbas")):
        if Q.get(k):
            L += ["", tit] + ["• " + x for x in Q[k][:3]]
    pa = Q.get("pauta") or {}
    if pa:
        L += ["", "🗓️ *PAUTA DO ALINHAMENTO*"] + ["• %s: %s" % (_c.NOME_V.get(k, k), v) for k, v in pa.items() if v]
    if props:
        L += ["", "🧠 *%d %s PARA O CÉREBRO DO JARBAS*" % (len(props), "PROPOSTA" if len(props) == 1 else "PROPOSTAS"),
              "Chegam uma por vez nas próximas mensagens, com o caso real que motivou cada uma."]
    au = N.get("audios") or {}
    L += ["", "_Áudios da semana: %d (sem transcrição: %d) · custo de IA: US$ %.2f_" % (
        au.get("total", 0), au.get("sem_transcricao", 0), N.get("custo_semana_usd", 0))]
    if Q.get("erro"):
        L.append("⚠️ A parte escrita falhou (%s); os casos acima foram descritos só pelos fatos medidos." % Q["erro"][:60])
    return _sem_travessao("\n".join(L))[:9000]


# ================================================================ previa (1x) e agenda
def _previa_job():
    ref = _db().collection(_c.COLL_EST).document("previa_28nov")
    try:
        _pv = ref.get().to_dict() or {}
        if _pv.get("estado") == "enviada" and _pv.get("versao") == VERSAO:
            ST["previa"]["estado"] = "ja_feita"; return
        ref.set({"estado": "rodando", "inicio": _c._iso(), "versao": VERSAO})
        ST["previa"]["estado"] = "teste_audio"
        try:
            teste_audio()
        except Exception as e:
            ST["teste_audio"] = {"erro": repr(e)[:140]}
        fim = _utc(); ini = fim - dt.timedelta(days=7)
        ST["previa"]["estado"] = "backfill_7d"
        backfill_sync(ini, fim, TETO_PREVIA_USD, MAX_PREVIA)
        ST["previa"]["estado"] = "deteccao"
        detectar_backfill()
        ST["previa"]["estado"] = "resumo"
        hoje = _c._sp_now().date()
        r = resumo(hoje - dt.timedelta(days=7), hoje, enviar=True, previa=True)
        ref.set({"estado": "enviada" if r.get("ok") else "falhou", "fim": _c._iso(), "r": r,
                 "envio": ST["resumo"].get("envio")}, merge=True)
        ST["previa"]["estado"] = "enviada" if r.get("ok") else "falhou"
    except Exception as e:
        ST["previa"].update({"estado": "erro", "erro": repr(e)[:160]})
        try:
            ref.set({"estado": "erro", "erro": repr(e)[:160]}, merge=True)
        except Exception:
            pass

def importar_reais():
    """As ultimas analises do drawer que sobraram em jarbas_analises viram 'sugestao real' (uma por conversa)."""
    import jarbas as _jb, fonte as _fonte
    db = _db(); n = 0
    for d in db.collection(_jb._CACHE_COLL).stream():
        x = d.to_dict() or {}
        an = x.get("analise") or {}
        if not an.get("mensagem") or not x.get("last_date"):
            continue
        sid = "real_%s_%s" % (d.id, re.sub(r"[^0-9]", "", str(x["last_date"]))[:14])
        ref = db.collection(COLL_SUG).document(sid)
        if ref.get().exists:
            continue
        try:
            fone = _fonte._fone_do_cid(d.id)
        except Exception:
            fone = None
        t = _c._parse(x["last_date"])
        if not fone or not t:
            continue
        ger = dt.datetime.fromtimestamp(int(x.get("gerado_em") or 0), dt.timezone.utc) if x.get("gerado_em") else t
        ref.set({"sid": sid, "conv": d.id, "fone": fone, "origem": "drawer_antigo", "last_date": _c._iso(t),
                 "sugerido_em": _c._iso(ger), "sugerido_dia": _c._sp(t).date().isoformat(),
                 "texto": an.get("mensagem"), "diagnostico": an.get("diagnostico"), "conducao": an.get("conducao"),
                 "temperatura": an.get("temperatura"), "modelo": x.get("modelo"), "cerebro": "v1",
                 "aberturas": [{"em": _c._iso(ger), "v": None, "nome": None}], "copias": [], "status": "aguardando"})
        n += 1
    ST["backfill"]["reais_importadas"] = n
    return n

def _lote_job():
    """Depois da previa: manda o resto do periodo (02/10 ate 7 dias atras) pela Batch API."""
    ref = _db().collection(_c.COLL_EST).document("backfill_lote")
    _lt = ref.get().to_dict() or {}
    if _lt.get("estado") in ("enviado", "coletado") and _lt.get("versao") == VERSAO:
        return
    if _lt.get("estado") == "enviado" and _lt.get("batch_id"):
        try:
            import anthropic
            anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"]).messages.batches.cancel(_lt["batch_id"])
        except Exception as e:
            print("[calib-bf] cancelar lote antigo:", repr(e)[:100], flush=True)
        ref.set({"estado": "cancelado", "cancelado_em": _c._iso()}, merge=True)
    fim = _utc() - dt.timedelta(days=7)
    ini = dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc)
    try:
        importar_reais()
    except Exception as e:
        ST["backfill"]["reais_erro"] = repr(e)[:120]
    try:
        backfill_lote_enviar(ini, fim)
    except Exception as e:
        ST["backfill"].update({"estado": "lote_erro", "erro": repr(e)[:160]})

def _semanal():
    hoje = _c._sp_now().date()
    fim_d = hoje - dt.timedelta(days=hoje.weekday() + 1)
    ini_d = fim_d - dt.timedelta(days=6)
    d = _db().collection(COLL_RES).document(ini_d.isoformat()).get().to_dict() or {}
    if d and not d.get("previa") and d.get("enviado_manual"):
        ST["resumo"]["pulado"] = "semana %s ja enviada manualmente" % ini_d.isoformat()
        return
    resumo(enviar=True)

def _resumo_manual_job():
    """29/11 (pedido do Xandao): roda AGORA o resumo oficial da semana 23/11 a 29/11 para testar as propostas no WhatsApp.
    O de segunda 07h pula essa semana para nao duplicar."""
    ref = _db().collection(_c.COLL_EST).document("resumo_manual_29nov")
    if (ref.get().to_dict() or {}).get("feito"):
        return
    ref.set({"feito": True, "inicio": _c._iso()}, merge=True)
    time.sleep(90)
    ini, fim = dt.date(2026, 11, 23), dt.date(2026, 11, 29)
    r = resumo(ini, fim, enviar=True, previa=False)
    _db().collection(COLL_RES).document(ini.isoformat()).set({"enviado_manual": True}, merge=True)
    ref.set({"r": json.loads(json.dumps(r, default=str)), "envio": json.loads(json.dumps(ST["resumo"].get("envio"), default=str)),
             "propostas_envio": json.loads(json.dumps(ST["resumo"].get("propostas_envio"), default=str)), "fim": _c._iso()}, merge=True)

REGRA_AVALIACAO = ("Fechamento: o convite para a Avaliacao com 2 horarios na mesma mensagem so acontece depois que a lead foi "
                   "acolhida, aquecida e qualificada e chegou ao ponto de decisao (perguntou valor, pagamento ou agenda, disse que "
                   "gostou ou quer, reagiu bem a uma oferta). Nunca convidar de forma fria ou antecipada, nem para quem ainda nao "
                   "respondeu a qualificacao. Pedir entrada para garantir uma condicao so em situacao especial com prazo real "
                   "(campanha com data, agenda limitada, reajuste anunciado), e o texto diz qual e o prazo. Dar preco quando a lead "
                   "pede, depois de criado o interesse, e correto.")

def aplicar_regra(texto, titulo, quem="Xandao (29/11, no chat)"):
    """Grava uma regra decidida pelo dono direto no cerebro (nova versao), sem passar pela proposta semanal. Idempotente."""
    import jarbas as _jb
    db = _db()
    atual = _jb._cerebro()
    if texto in atual:
        return {"ok": True, "ja_tinha": True, "versao": _jb.versao_ativa()}
    n = len([d for d in db.collection("jarbas_cerebro").stream() if d.id != "ativo"]) + 2
    nova = "v%d" % n
    cab = "## Ajustes aprovados pelo gestor (calibração semanal)"
    atual = "\n".join(l for l in atual.split("\n") if not l.startswith("- Fechamento: o padrao e sempre conduzir"))  # substitui a regra de 29/11
    t = atual if cab in atual else atual.rstrip() + "\n\n" + cab
    t += "\n- %s" % texto
    db.collection("jarbas_cerebro").document(nova).set({"texto": t, "criado_em": _c._iso(), "por": quem, "base": _jb.versao_ativa(),
                                                        "ajuste": {"titulo": titulo, "texto_para_cerebro": texto}})
    db.collection("jarbas_cerebro").document("ativo").set({"versao": nova, "em": _c._iso(), "por": quem})
    _jb.recarregar_cerebro()
    return {"ok": True, "versao": nova}

def _refazer_v4_job():
    """29/11: aplica as correcoes do Xandao e refaz o resumo da semana 23/11 SEM enviar. Ele valida no chat antes."""
    ref = _db().collection(_c.COLL_EST).document("refazer_v8_30nov")
    if (ref.get().to_dict() or {}).get("fim"):
        return
    ref.set({"inicio": _c._iso(), "tentativa": _c._iso()}, merge=True)   # retoma sozinho se o Render reiniciar no meio
    time.sleep(60)
    out = {}
    try:
        _db().collection(_c.COLL_EST).document("propostas_whats").set({"atual": None, "pausado": "refazer_v4"}, merge=True)
        out["regra"] = aplicar_regra(REGRA_AVALIACAO, "Avaliação é o padrão; entrada só com prazo real")
        ini, fim = dt.date(2026, 11, 23), dt.date(2026, 11, 29)
        out["resumo"] = resumo(ini, fim, enviar=False, previa=False)
        _db().collection(COLL_RES).document(ini.isoformat()).set({"enviado_manual": True, "aguardando_ok": True}, merge=True)
        out["diag"] = ST["resumo"].get("diag")
    except Exception as e:
        import traceback
        out["erro"] = repr(e)[:200]; out["tb"] = traceback.format_exc()[-1500:]
    ref.set(json.loads(json.dumps(out, default=str)) | {"fim": _c._iso()}, merge=True)

_RX_DATA = re.compile(r"\b(\d{1,2})/(\d{1,2})\b")

def _so_da_semana(itens, ini_d, fim_d):
    """Tira itens que citam datas fora do periodo (ex.: 'o que funcionou' com caso de 11/11 na semana de 23/11)."""
    out = []
    for x in itens or []:
        ok = True
        for d_, m_ in _RX_DATA.findall(x or ""):
            try:
                dd = dt.date(ini_d.year, int(m_), int(d_))
            except ValueError:
                continue
            if not (ini_d <= dd <= fim_d + dt.timedelta(days=7)):
                ok = False
        if ok:
            out.append(x)
    return out

def remontar(semana):
    """Remonta o texto salvo com as ultimas correcoes (sem IA). Devolve o texto."""
    ref = _db().collection(COLL_RES).document(semana)
    doc = ref.get().to_dict() or {}
    try:
        ini_d = dt.date.fromisoformat(doc["semana"]); fim_d = dt.date.fromisoformat(doc["fim"])
        Q = dict(doc.get("qualitativo") or {})
        for k in ("funcionou", "vendedora_melhor", "falhas_jarbas"):
            Q[k] = _so_da_semana(Q.get(k), ini_d, fim_d)
        N = doc.get("numeros") or {}
        N.setdefault("situacao", {}); N.setdefault("grupos", {}); N.setdefault("total", 0)
        texto = formatar(ini_d, fim_d, N, Q, doc.get("propostas") or [], {}, False)
        ref.set({"texto": texto, "qualitativo": Q}, merge=True)
    except Exception as e:
        texto = doc.get("texto") or ""
        print("[calib-semana] remontar texto falhou:", repr(e)[:120], flush=True)
    return texto, doc

def enviar_semana(semana):
    """Envia o resumo ja gerado + a 1a proposta, depois do OK do Xandao."""
    import diario as _d
    ref = _db().collection(COLL_RES).document(semana)
    texto, doc = remontar(semana)
    oks = [_d.enviar(t) for t in partes(texto)]
    r = {"partes": len(oks), "ok": all(o.get("ok") for o in oks)}
    if doc.get("propostas"):
        r["propostas"] = enviar_propostas(semana)
    ref.set({"aguardando_ok": False, "enviado_em": _c._iso()}, merge=True)
    return r

ENVIO_AGENDADO = {"semana": "2026-11-23", "quando": dt.datetime(2026, 11, 30, 10, 0, tzinfo=dt.timezone.utc)}   # 07h00 de Sao Paulo

def _envio_agendado():
    """30/11 (pedido do Xandao): envia o resumo corrigido da semana 23/11 as 07h. Uma vez so; sobrevive a reinicio."""
    try:
        if _utc() < ENVIO_AGENDADO["quando"]:
            return
        ref = _db().collection(_c.COLL_EST).document("envio_agendado_30nov")
        if (ref.get().to_dict() or {}).get("enviado"):
            return
        ref.set({"enviado": True, "em": _c._iso()}, merge=True)
        r = enviar_semana(ENVIO_AGENDADO["semana"])
        ref.set({"r": json.loads(json.dumps(r, default=str))}, merge=True)
    except Exception as e:
        print("[calib-semana] envio agendado:", repr(e)[:120], flush=True)

def iniciar(sched):
    if sched is None or os.environ.get("CALIB_SEMANA_ON", "1") == "0":
        return
    sched.add_job(_semanal, "cron", day_of_week="mon", hour=7, minute=0, max_instances=1)
    sched.add_job(backfill_lote_coletar, "interval", minutes=20, max_instances=1, coalesce=True)
    sched.add_job(_envio_agendado, "interval", minutes=3, max_instances=1, coalesce=True)
    try:
        import coletor as _col
        if hook_respostas not in _col.NOVIDADE_HOOKS:
            _col.NOVIDADE_HOOKS.append(hook_respostas)
    except Exception as e:
        print("[calib-semana] hook respostas:", repr(e)[:100], flush=True)
    threading.Thread(target=_regen_job, daemon=True).start()
    threading.Thread(target=_resumo_manual_job, daemon=True).start()
    threading.Thread(target=_refazer_v4_job, daemon=True).start()
    threading.Thread(target=lambda: (time.sleep(45), remontar(ENVIO_AGENDADO["semana"])), daemon=True).start()
    if os.environ.get("CALIB_RESGATE_AUDIO_ON", "1") != "0":
        threading.Thread(target=_resgate_job, daemon=True).start()
    if os.environ.get("CALIB_PREVIA_ON", "1") != "0":
        def _seq():
            time.sleep(150)
            _previa_job()
            _lote_job()
        threading.Thread(target=_seq, daemon=True).start()
    print("[calib-semana] ligado: resumo seg 07h00 + coleta do lote a cada 20 min + previa 1x", flush=True)

def status():
    return {k: v for k, v in ST.items()}
