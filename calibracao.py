# -*- coding: utf-8 -*-
"""
IDM - Calibracao do Jarbas (27/11/2026, aprovado pelo Xandao). ADITIVO: nao muda termometro, painel, Diario nem gate.

Etapa A  Sugestao automatica: a lead mandou mensagem e esta esperando resposta (balde quente/morno/frio/cross_sell)
         -> depois de CALIB_DEBOUNCE_MIN o Jarbas (Sonnet, mesmo cerebro do drawer) gera a sugestao e ela fica gravada
         intocada em jarbas_sugestoes. O drawer reusa a MESMA sugestao (cache do jarbas.analisar por ultima mensagem).
         So das CALIB_HORA_INI as CALIB_HORA_FIM, com teto diario CALIB_TETO_DIA.
Uso      Abertura do drawer e clique em "Copiar" gravados por usuario (login do app) na sugestao vigente.
Etapa B  Deteccao (sem IA): 1a resposta da equipe depois da mensagem da lead (mensagens em sequencia de ate
         CALIB_JUNTA_MIN min sao juntadas) x texto sugerido -> igual / ajustou / diferente / audio / sem_envio /
         antes_da_sugestao. Uso da ferramenta: copiou / abriu / nao_abriu.
Etapa C  Resultado CALIB_JANELA_RES_H depois da resposta: lead respondeu? avancou de etapa? agendou? perdeu?

O cerebro NUNCA e alterado aqui. Etapas D (resumo de segunda) e E (aprovacao) vem no deploy 2.
"""
import os, re, time, threading, unicodedata, difflib, datetime as dt

import firebase_writer as _fw

ON = os.environ.get("CALIB_ON", "1") != "0"
HORA_INI = int(os.environ.get("CALIB_HORA_INI", "8"))
HORA_FIM = int(os.environ.get("CALIB_HORA_FIM", "20"))          # gera ate 20h59
TETO_DIA = int(os.environ.get("CALIB_TETO_DIA", "150"))
DEBOUNCE_MIN = float(os.environ.get("CALIB_DEBOUNCE_MIN", "2"))
MAX_IDADE_H = float(os.environ.get("CALIB_MAX_IDADE_H", "12"))   # lead esperando ha mais que isso: nao gera
POR_CICLO = int(os.environ.get("CALIB_POR_CICLO", "6"))
JANELA_RESP_H = float(os.environ.get("CALIB_JANELA_RESP_H", "24"))
JANELA_RES_H = float(os.environ.get("CALIB_JANELA_RES_H", "72"))
SIM_IGUAL = float(os.environ.get("CALIB_SIM_USEI", "0.85"))
SIM_AJUSTOU = float(os.environ.get("CALIB_SIM_AJUSTEI", "0.50"))
JUNTA_MIN = float(os.environ.get("CALIB_JUNTA_MIN", "3"))

COLL_SUG = os.environ.get("CALIB_COLL_SUG", "jarbas_sugestoes")
COLL_CONV = "calib_conv"          # {cid}: ultima sugestao e ultima lt processada
COLL_EST = "calib_estado"         # contador_{dia}
CEREBRO_VERSAO = os.environ.get("JARBAS_CEREBRO_VERSAO", "v1")
BALDES = ("responder_agora", "quente", "morno", "frio", "cross_sell")   # 01/12: + responder_agora
VENDEDORAS = ("julia", "isadora")
NOME_V = {"julia": "Julia", "isadora": "Isadora"}

ST = {"auto": {"ultima": None, "geradas_boot": 0, "puladas_teto": 0, "erro": None, "ultimo_erro_em": None},
      "deteccao": {"ultima": None, "respondidas": 0, "fechadas": 0, "erro": None},
      "registro": {"gravadas_boot": 0, "erro": None}, "uso": {"eventos_boot": 0, "erro": None}}
_LOCK_AUTO = threading.Lock()
_LOCK_DET = threading.Lock()
_TERM_GET = None
_CTX_CE = None


# ---------------------------------------------------------------- utilitarios
def _utc():
    return dt.datetime.now(dt.timezone.utc)

def _iso(d=None):
    return (d or _utc()).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

def _parse(iso):
    if not iso:
        return None
    try:
        d = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None

def _sp(d):
    return d.astimezone(dt.timezone(dt.timedelta(hours=-3))) if d else None

def _sp_now():
    return _sp(_utc())

def _db():
    return _fw._get_db()

def _fone(p):
    import motor_cruzamento as _cruz
    return _cruz._fone(p)

def _versao():
    try:
        import jarbas as _jb
        return _jb.versao_ativa()
    except Exception:
        return CEREBRO_VERSAO

def _sid(cid, last_date):
    return "%s_%s" % (cid, re.sub(r"[^0-9]", "", str(last_date or ""))[:17] or "x")

def _vkey(nome):
    n = unicodedata.normalize("NFKD", (nome or "").strip().lower())
    n = "".join(c for c in n if not unicodedata.combining(c))
    for v in VENDEDORAS:
        if n.startswith(v):
            return v
    return None

def _norm_txt(s):
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()

def similaridade(a, b):
    a, b = _norm_txt(a), _norm_txt(b)
    if not a or not b:
        return 0.0
    return round(difflib.SequenceMatcher(None, a, b, autojunk=False).ratio(), 3)

def classe_conteudo(sim):
    if sim >= SIM_IGUAL:
        return "igual"
    if sim >= SIM_AJUSTOU:
        return "ajustou"
    return "diferente"


# ---------------------------------------------------------------- CRM (estagio do lead, so leitura do banco)
_RANK = {"entrada": 1, "qualifica": 2, "agendamento": 3, "reagendamento": 3, "no-show": 3, "no show": 3,
         "orcamento": 4, "orçamento": 4, "recupera": 2, "ganho": 6}

def _rank(estagio):
    e = _norm_txt(estagio)
    if not e:
        return 0
    if e.startswith(("perdido", "desqualific")):
        return -1
    for k, r in _RANK.items():
        if e.startswith(_norm_txt(k)):
            return r
    return 0

def estagio_atual(fone):
    """(pipeline, estagio) da oportunidade principal do lead (LEADS viva > mais recente)."""
    if not fone:
        return None, None
    try:
        ops = [d.to_dict() or {} for d in _db().collection(os.environ.get("ESCUTA_CRM_COLL", "escuta_crm"))
               .where("fone", "==", fone).limit(10).stream()]
    except Exception:
        return None, None
    if not ops:
        return None, None
    ops.sort(key=lambda o: str(o.get("atualizado_em_ce") or ""), reverse=True)
    leads = [o for o in ops if str(o.get("pipeline") or "").upper().startswith("LEADS") and _rank(o.get("estagio")) >= 0]
    o = (leads or ops)[0]
    return o.get("pipeline"), o.get("estagio")


# ---------------------------------------------------------------- Etapa A: registro
def registrar_sugestao(conv_id, analise, last_date, meta):
    """Hook do jarbas.analisar (drawer ou automatico). Idempotente por conversa + ultima mensagem."""
    if not ON or not analise or not analise.get("mensagem"):
        return
    try:
        db = _db()
        if db is None:
            return
        cid = str(conv_id)
        sid = _sid(cid, last_date)
        ref = db.collection(COLL_SUG).document(sid)
        if ref.get().exists:
            db.collection(COLL_CONV).document(cid).set({"ultima_sid": sid}, merge=True)
            return
        fone = _fone(meta.get("telefone")) if meta.get("telefone") else None
        if not fone:
            try:
                import fonte as _fonte
                fone = _fonte._fone_do_cid(cid)
            except Exception:
                fone = None
        pz, est = estagio_atual(fone)
        dono = None
        try:
            fx = db.collection("escuta_leads").document(fone).get().to_dict() or {} if fone else {}
            dono = (fx.get("crm") or {}).get("vendedor") or (fx.get("conduta") or {}).get("atendente")
        except Exception:
            pass
        agora = _utc()
        ref.set({"sid": sid, "conv": cid, "fone": fone, "nome": meta.get("nome"),
                 "origem": meta.get("_origem") or "drawer", "last_date": last_date, "sugerido_em": _iso(agora),
                 "sugerido_dia": _sp(agora).date().isoformat(),
                 "texto": analise.get("mensagem"), "diagnostico": analise.get("diagnostico"),
                 "conducao": analise.get("conducao"), "temperatura": analise.get("temperatura"),
                 "temp_termometro": meta.get("temperatura"),
                 "pipeline_antes": pz, "estagio_antes": est, "dono": dono, "dono_v": _vkey(dono),
                 "modelo": os.environ.get("JARBAS_MODEL", "claude-sonnet-5-5"), "cerebro": _versao(),
                 "aberturas": [], "copias": [], "status": "aguardando"})
        db.collection(COLL_CONV).document(cid).set({"ultima_sid": sid, "ultima_em": _iso(agora)}, merge=True)
        ST["registro"]["gravadas_boot"] += 1
    except Exception as e:
        ST["registro"]["erro"] = repr(e)[:160]
        print("[calib] registro erro:", repr(e)[:160], flush=True)


# ---------------------------------------------------------------- uso da ferramenta (drawer / copiar)
def registrar_uso(conv_id, evento, uid, nome):
    """evento: abriu | copiou. Vai para a sugestao vigente da conversa."""
    if not ON or evento not in ("abriu", "copiou"):
        return {"ok": False}
    try:
        from google.cloud import firestore as _gfs
        db = _db()
        cid = str(conv_id)
        c = db.collection(COLL_CONV).document(cid).get().to_dict() or {}
        sid = c.get("ultima_sid")
        item = {"uid": uid, "nome": nome, "v": _vkey(nome), "em": _iso()}
        db.collection("calib_uso").add(dict(item, conv=cid, evento=evento, sid=sid))
        if sid:
            db.collection(COLL_SUG).document(sid).set(
                {("aberturas" if evento == "abriu" else "copias"): _gfs.ArrayUnion([item])}, merge=True)
        ST["uso"]["eventos_boot"] += 1
        return {"ok": True, "sid": sid}
    except Exception as e:
        ST["uso"]["erro"] = repr(e)[:160]
        return {"ok": False, "erro": repr(e)[:100]}


def registrar_feedback(conv_id, voto, motivo, texto, uid, nome):
    """👍/👎 opcional da vendedora na sugestao vigente. Aprendizado, nunca cobranca."""
    try:
        from google.cloud import firestore as _gfs
        db = _db(); cid = str(conv_id)
        sid = (db.collection(COLL_CONV).document(cid).get().to_dict() or {}).get("ultima_sid")
        item = {"uid": uid, "nome": nome, "v": _vkey(nome), "voto": int(voto), "motivo": (motivo or "")[:20],
                "texto": (texto or "")[:800], "em": _iso()}
        db.collection("calib_feedback").add(dict(item, conv=cid, sid=sid))
        if sid:
            db.collection(COLL_SUG).document(sid).set({"feedback": _gfs.ArrayUnion([item])}, merge=True)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "erro": repr(e)[:100]}


# ---------------------------------------------------------------- Etapa A: geracao automatica
def _contador(dia, inc=0):
    ref = _db().collection(COLL_EST).document("contador_" + dia)
    if inc:
        from google.cloud import firestore as _gfs
        ref.set({"n": _gfs.Increment(inc), "dia": dia}, merge=True)
        return None
    return int((ref.get().to_dict() or {}).get("n") or 0)

def ciclo_auto():
    if not ON or _TERM_GET is None:
        return {"skip": "desligado"}
    agora = _sp_now()
    if not (HORA_INI <= agora.hour <= HORA_FIM):
        return {"skip": "fora do horario"}
    if not _LOCK_AUTO.acquire(blocking=False):
        return {"skip": "ja rodando"}
    try:
        import jarbas as _jb
        res = _TERM_GET() or {}
        if not res:
            return {"skip": "termometro vazio"}
        dia = agora.date().isoformat()
        usadas = _contador(dia)
        db = _db()
        cand = []
        _vistos = set()
        for b in BALDES:
            for it in res.get(b) or []:
                if not (it.get("pendencia") == "Lead esperando resposta" or str(it.get("pendencia") or "").startswith("Encerrar")) or it.get("escalado"):
                    continue
                if str(it.get("conv")) in _vistos:
                    continue
                _vistos.add(str(it.get("conv")))
                lt = _parse(it.get("lt"))
                if not lt:
                    continue
                idade_min = (_utc() - lt).total_seconds() / 60.0
                if idade_min < DEBOUNCE_MIN or idade_min > MAX_IDADE_H * 60:
                    continue
                cand.append((idade_min, b, it))
        cand.sort(key=lambda x: x[0])              # mais recente primeiro: e a que a vendedora vai responder agora
        feitas = 0
        for _idade, b, it in cand:
            cid = str(it.get("conv"))
            c = db.collection(COLL_CONV).document(cid).get().to_dict() or {}
            if c.get("auto_lt") == it.get("lt"):
                continue
            if usadas + feitas >= TETO_DIA:
                ST["auto"]["puladas_teto"] += 1
                break
            if feitas >= POR_CICLO:
                break
            ce = {}
            try:
                ce = _CTX_CE(it.get("telefone"), it.get("nome")) if (_CTX_CE and it.get("telefone")) else {}
            except Exception:
                ce = {}
            r = _jb.analisar(cid, {"nome": it.get("nome"), "temperatura": it.get("temperatura") or b, "origem": it.get("identidade"), "acao": it.get("acao") or "",
                                   "identidade": it.get("identidade"), "ce": ce, "telefone": it.get("telefone"),
                                   "_origem": "auto"})
            db.collection(COLL_CONV).document(cid).set({"auto_lt": it.get("lt"), "auto_em": _iso(),
                                                        "auto_ok": bool(r.get("ok"))}, merge=True)
            if r.get("ok") and not r.get("cache"):
                feitas += 1
                ST["auto"]["geradas_boot"] += 1
            elif not r.get("ok"):
                ST["auto"]["erro"] = str(r.get("motivo"))[:160]; ST["auto"]["ultimo_erro_em"] = _iso()
            time.sleep(0.5)
        if feitas:
            _contador(dia, feitas)
        ST["auto"]["ultima"] = _iso()
        return {"ok": True, "candidatas": len(cand), "geradas": feitas, "usadas_hoje": usadas + feitas}
    except Exception as e:
        ST["auto"]["erro"] = repr(e)[:160]; ST["auto"]["ultimo_erro_em"] = _iso()
        print("[calib] auto erro:", repr(e)[:160], flush=True)
        return {"ok": False, "erro": repr(e)[:160]}
    finally:
        _LOCK_AUTO.release()


# ---------------------------------------------------------------- Etapas B e C: deteccao e resultado
def _msgs_fone(fone, desde):
    """Mensagens gravadas do fone a partir de 'desde' (UTC), ordem cronologica."""
    out = []
    ref = _db().collection(os.environ.get("COLETOR_COLL_CONV", "escuta_conversas")).document(fone)
    mes_min = _sp(desde).strftime("%Y-%m")
    for col in ref.collections():
        if not col.id.startswith("msgs_") or col.id[5:] < mes_min:
            continue
        for d in col.stream():
            m = d.to_dict() or {}
            t = _parse(m.get("data"))
            if t and t > desde:
                m["_t"] = t
                out.append(m)
    out.sort(key=lambda m: m["_t"])
    return out

_AUDIO = ("audio", "ptt", "voice")

def _uso_antes(s, t0):
    def antes(lst):
        return [x for x in (lst or []) if _parse(x.get("em")) and _parse(x.get("em")) <= t0]
    cp, ab = antes(s.get("copias")), antes(s.get("aberturas"))
    if cp:
        return "copiou", cp[0].get("v")
    if ab:
        return "abriu", ab[0].get("v")
    return "nao_abriu", None

def _detectar(s, agora):
    """Devolve o update da sugestao (ou None se ainda esta aguardando)."""
    fone = s.get("fone")
    base = _parse(s.get("last_date")) or _parse(s.get("sugerido_em"))
    sug_em = _parse(s.get("sugerido_em"))
    if not fone or not base:
        return {"status": "fechada", "classe": "sem_dado"}
    ms = [m for m in _msgs_fone(fone, base) if str(m.get("conv")) == str(s.get("conv"))]
    eq = [m for m in ms if m.get("de") == "equipe"]
    if not eq:
        if (agora - base).total_seconds() > JANELA_RESP_H * 3600:
            return {"status": "respondida", "classe": "sem_envio", "uso": "sem_envio", "resposta_em": None,
                    "vendedora_turno": None,
                    "resposta_dia": _sp(base + dt.timedelta(hours=JANELA_RESP_H)).date().isoformat(),
                    "vendedora": s.get("dono_v"), "ref_resultado": _iso(base)}
        return None
    t0 = eq[0]["_t"]
    # sequencia curta da equipe (para na 1a mensagem da lead ou num intervalo maior que JUNTA_MIN)
    bloco, ult = [], t0
    for m in ms:
        if m["_t"] < t0:
            continue
        if m.get("de") != "equipe" or (m["_t"] - ult).total_seconds() > JUNTA_MIN * 60:
            break
        bloco.append(m); ult = m["_t"]
    texto = " ".join((m.get("texto") or "").strip() for m in bloco if (m.get("texto") or "").strip())
    remet = next((m.get("remetente") for m in bloco if m.get("remetente")), None)
    v = _vkey(remet)
    upd = {"status": "respondida", "resposta_em": _iso(t0), "resposta_dia": _sp(t0).date().isoformat(),
           "resposta_texto": texto[:2000], "resposta_msgs": len(bloco), "remetente": remet,
           "vendedora": v or "outro", "ref_resultado": _iso(ult)}
    if sug_em and t0 < sug_em:
        upd.update({"classe": "antes_da_sugestao", "uso": "antes_da_sugestao", "similaridade": None})
        return upd
    if not texto and any((m.get("tipo") or "").lower() in _AUDIO for m in bloco):
        upd.update({"classe": "audio", "similaridade": None})
    else:
        sim = similaridade(s.get("texto"), texto)
        upd.update({"classe": classe_conteudo(sim), "similaridade": sim})
    uso, _uv = _uso_antes(s, t0)
    upd["uso"] = "backfill" if s.get("origem") == "backfill" else uso
    # sugestao vencida: a lead mandou outra mensagem e ganhou sugestao nova antes da resposta
    if any(m.get("de") == "lead" and m["_t"] < t0 for m in ms):
        upd["observacao"] = "lead escreveu de novo antes da resposta"
    return upd

def _resultado(s, agora):
    ref = _parse(s.get("ref_resultado"))
    if not ref or (agora - ref).total_seconds() < JANELA_RES_H * 3600:
        return None
    fone = s.get("fone")
    fim = ref + dt.timedelta(hours=JANELA_RES_H)
    ms = [m for m in _msgs_fone(fone, ref) if m["_t"] <= fim and str(m.get("conv")) == str(s.get("conv"))] if fone else []
    respondeu = any(m.get("de") == "lead" for m in ms)
    pz, est = estagio_atual(fone)
    r0, r1 = _rank(s.get("estagio_antes")), _rank(est)
    perdido = r1 == -1 and r0 != -1
    if s.get("origem") in ("backfill", "drawer_antigo") or not s.get("estagio_antes"):
        avancou = None                       # sem a etapa do dia: so a situacao de hoje vale
        agendou = r1 >= 3
        perdido = r1 == -1
    else:
        avancou = r1 > r0
        agendou = r1 >= 3 and r0 < 3
    return {"status": "fechada", "resultado": {"respondeu": bool(respondeu), "estagio_depois": est,
            "pipeline_depois": pz, "avancou": avancou if avancou is None else bool(avancou), "agendou": bool(agendou), "perdido": bool(perdido),
            "medido_em": _iso(agora)}}

def ciclo_deteccao():
    if not ON:
        return {"skip": "desligado"}
    if not _LOCK_DET.acquire(blocking=False):
        return {"skip": "ja rodando"}
    try:
        db = _db()
        agora = _utc()
        nr = nf = 0
        for d in db.collection(COLL_SUG).where("status", "==", "aguardando").limit(400).stream():
            s = d.to_dict() or {}
            try:
                upd = _detectar(s, agora)
            except Exception as e:
                upd = None; ST["deteccao"]["erro"] = repr(e)[:160]
            if upd:
                upd["detectado_em"] = _iso(agora)
                d.reference.set(upd, merge=True); nr += 1
        for d in db.collection(COLL_SUG).where("status", "==", "respondida").limit(400).stream():
            s = d.to_dict() or {}
            try:
                upd = _resultado(s, agora)
            except Exception as e:
                upd = None; ST["deteccao"]["erro"] = repr(e)[:160]
            if upd:
                d.reference.set(upd, merge=True); nf += 1
        ST["deteccao"].update({"ultima": _iso(), "respondidas": ST["deteccao"]["respondidas"] + nr,
                               "fechadas": ST["deteccao"]["fechadas"] + nf})
        return {"ok": True, "respondidas": nr, "fechadas": nf}
    except Exception as e:
        ST["deteccao"]["erro"] = repr(e)[:160]
        print("[calib] deteccao erro:", repr(e)[:160], flush=True)
        return {"ok": False, "erro": repr(e)[:160]}
    finally:
        _LOCK_DET.release()


# ---------------------------------------------------------------- bloco do alinhamento 10h30
def uso_do_dia(dia):
    """{v: contagens} das respostas da equipe no dia (SP) que tinham sugestao do Jarbas."""
    out = {v: {"respostas": 0, "copiou": 0, "abriu": 0, "nao_abriu": 0, "antes": 0, "sem_envio": 0,
               "igual": 0, "ajustou": 0, "diferente": 0, "audio": 0, "sem_abrir": []} for v in VENDEDORAS}
    try:
        for d in _db().collection(COLL_SUG).where("resposta_dia", "==", dia).stream():
            s = d.to_dict() or {}
            v = s.get("vendedora")
            if v not in out:
                continue
            o = out[v]
            u = s.get("uso")
            if u == "sem_envio":
                o["sem_envio"] += 1; continue
            if u == "antes_da_sugestao":
                o["antes"] += 1; continue
            o["respostas"] += 1
            if u in ("copiou", "abriu", "nao_abriu"):
                o[u] += 1
            if s.get("classe") in ("igual", "ajustou", "diferente", "audio"):
                o[s["classe"]] += 1
            if u == "nao_abriu" and len(o["sem_abrir"]) < 5:
                o["sem_abrir"].append(s.get("nome") or "(sem nome)")
    except Exception as e:
        print("[calib] uso_do_dia erro:", repr(e)[:120], flush=True)
    return out

def _pct(a, b):
    return "%d%%" % round(100.0 * a / b) if b else "0%"

def bloco_alinhamento(dia, v):
    """Linhas do bloco 'Uso do termometro' para o alinhamento de v. Lista vazia se nao ha dado."""
    o = uso_do_dia(dia).get(v) or {}
    n = o.get("respostas", 0)
    if not n and not o.get("sem_envio"):
        return []
    L = ["🌡️ *USO DO TERMÔMETRO (ontem)*",
         "• Respostas a leads com sugestão do Jarbas pronta: %d" % n,
         "• Abriu o termômetro antes de responder: %d de %d (%s)" % (o["copiou"] + o["abriu"], n, _pct(o["copiou"] + o["abriu"], n)),
         "• Copiou a sugestão: %d (%s)" % (o["copiou"], _pct(o["copiou"], n)),
         "• Respondeu sem abrir: %d (%s)" % (o["nao_abriu"], _pct(o["nao_abriu"], n)),
         "• Texto enviado x sugestão: igual %d · ajustou %d · diferente %d · áudio %d" % (o["igual"], o["ajustou"], o["diferente"], o["audio"])]
    if o.get("sem_envio"):
        L.append("• Leads com sugestão pronta e sem resposta em 24h: %d" % o["sem_envio"])
    if o.get("sem_abrir"):
        L.append("• Respondeu sem abrir: " + ", ".join(o["sem_abrir"]))
    L.append("👉 *Como deveria:* abrir o lead no termômetro antes de responder. A sugestão já está pronta lá.")
    return L


# ---------------------------------------------------------------- status e partida
def status():
    out = {"ligado": ON, "janela": "%02dh-%02dh59" % (HORA_INI, HORA_FIM), "teto_dia": TETO_DIA,
           "limiares": {"igual": SIM_IGUAL, "ajustou": SIM_AJUSTOU}, "janelas_h": {"resposta": JANELA_RESP_H, "resultado": JANELA_RES_H},
           **ST}
    try:
        db = _db()
        dia = _sp_now().date().isoformat()
        out["geradas_hoje_auto"] = _contador(dia)
        cnt = {}
        for st in ("aguardando", "respondida", "fechada"):
            try:
                cnt[st] = db.collection(COLL_SUG).where("status", "==", st).count().get()[0][0].value
            except Exception:
                cnt[st] = None
        out["sugestoes"] = cnt
    except Exception as e:
        out["erro_status"] = repr(e)[:120]
    return out

def iniciar(sched, term_getter, ctx_ce):
    global _TERM_GET, _CTX_CE
    _TERM_GET, _CTX_CE = term_getter, ctx_ce
    try:
        import jarbas as _jb
        if registrar_sugestao not in _jb.SUGESTAO_HOOKS:
            _jb.SUGESTAO_HOOKS.append(registrar_sugestao)
    except Exception as e:
        print("[calib] hook nao ligou:", repr(e)[:120], flush=True)
    if sched is None or not ON:
        print("[calib] desligado (CALIB_ON=0 ou sem scheduler)", flush=True)
        return
    sched.add_job(ciclo_auto, "interval", minutes=2, max_instances=1, coalesce=True)
    sched.add_job(ciclo_deteccao, "interval", minutes=30, max_instances=1, coalesce=True)
    try:
        import coletor as _col
        _col.registrar_extra("calibracao", lambda: {k: ST[k] for k in ST})
    except Exception:
        pass
    print("[calib] ligado: sugestao automatica 2 min (%02dh-%02dh59, teto %d/dia) + deteccao 30 min" % (HORA_INI, HORA_FIM, TETO_DIA), flush=True)
