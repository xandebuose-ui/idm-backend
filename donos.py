# -*- coding: utf-8 -*-
"""
IDM - ETAPA 1 (26/11/2026, aprovado pelo Xandao): DONO DO LEAD + FILA + NOME PADRAO.
- Oportunidade aberta (funis LEADS e REATIVACAO) no nome da FILA (usuario Alexandre Buose, padrao dos
  gatilhos do CE) passa para QUEM ATENDEU a conversa (1a mensagem da equipe com remetente identificado).
- Fila = "Sem dona (fila)", nunca vendedora. Horario comercial (9h-20h): >15 min na fila -> aviso no
  WhatsApp da Julia e da Isadora (1x por oportunidade) + item no "Atencao agora". Fora do horario: acumula
  e as 9h15 vai um resumo do que segue na fila.
- Cadastro de lead com emoji no nome: so emoji -> "Lead (DDD) NNNNN-NNNN"; com emoji -> emoji removido.
Roda a cada 2 min. Auditoria em escuta_donos/{AAAA-MM-DD}; fila atual em escuta_fila/atual.
"""
import os, re, json, unicodedata, datetime as dt
import urllib.request as _ur, urllib.error as _ue

import firebase_writer as _fw
import motor_cruzamento as _cruz

FILA_ID = int(os.environ.get("FILA_SELLER_ID", "96191"))
FILA_NOMES = {"alexandre buose", "dayane mafra", ""}
PIPES = ("LEADS", "REATIV")
SELLERS_FIXOS = {"julia ignácio": 96854, "isadora rodrigues santos": 103957}
MAX_TROCAS = 40
ST = {"ultima": None, "ok": None, "erro": None, "trocas": 0, "nomes": 0, "fila": 0, "avisos": 0}

def _sp_now():
    return dt.datetime.utcnow() - dt.timedelta(hours=3)

def _req(method, path, body=None):
    tok = _cruz._app_jwt()
    if not tok:
        raise RuntimeError("sem app_jwt")
    data = json.dumps(body).encode() if body is not None else None
    rq = _ur.Request(_cruz.INTERNAL + "/api/" + path.lstrip("/"), data=data, method=method, headers={
        "Authorization": "Bearer " + tok, "User-Agent": _cruz.mf.UA, "Accept": "application/json",
        "Content-Type": "application/json"})
    with _ur.urlopen(rq, timeout=45) as r:
        t = r.read().decode("utf-8", "ignore")
        return json.loads(t) if t.strip().startswith(("{", "[")) else t

def _emoji(s):
    return any(unicodedata.category(c) == "So" or ord(c) >= 0x1F000 or c in "‍️" for c in (s or ""))

def _limpa(s):
    s = re.sub(r"[‍️]", "", s or "")
    s = "".join(c for c in s if not (unicodedata.category(c) == "So" or ord(c) >= 0x1F000))
    return re.sub(r"\s+", " ", s).strip()

def _nome_padrao(nome, fone_e164):
    if not _emoji(nome) and (nome or "").strip():
        return None
    limpo = _limpa(nome)
    if re.search(r"[A-Za-zÀ-ÿ]", limpo):
        return limpo
    d = re.sub(r"\D", "", fone_e164 or "")
    if d.startswith("55"):
        d = d[2:]
    if len(d) < 10:
        return None
    return "Lead (%s) %s-%s" % (d[:2], d[2:-4], d[-4:])

def _quem_atendeu(db, fone10, desde_iso, mapa):
    """1a mensagem da equipe (usuario humano identificado e que e vendedora) na conversa."""
    ref = db.collection("escuta_conversas").document(fone10)
    melhor = None
    for col in ref.collections():
        for m in col.stream():
            d = m.to_dict() or {}
            if d.get("de") != "equipe" or d.get("sender_type") != "users":
                continue
            nome = (d.get("remetente") or "").strip().lower()
            if nome in FILA_NOMES or nome not in mapa:
                continue
            k = str(d.get("data") or "")
            if melhor is None or k < melhor[0]:
                melhor = (k, nome)
    return mapa.get(melhor[1]) if melhor else None

def _troca_dono(o, seller_id):
    b = {"title": o.get("title"), "customer_id": o.get("customer_id"), "crm_pipeline_id": o.get("crm_pipeline_id"),
         "crm_pipeline_stage_id": o.get("crm_pipeline_stage_id"), "seller_id": seller_id, "origin_id": o.get("origin_id"),
         "priority": o.get("priority"), "amount": o.get("amount") or 0, "observations": o.get("observations"),
         "expected_close_date": o.get("expected_close_date"), "tags_uuids": o.get("tags_uuids") or []}
    _req("PUT", "crm/opportunity/" + o["uuid"], b)
    chk = _req("GET", "crm/opportunity/" + o["uuid"])
    ok = (chk or {}).get("seller_id") == seller_id
    if ok and chk.get("sale_quote_id"):
        try:
            _sync_orc(chk["sale_quote_id"], _pessoa(seller_id))
        except Exception as e:
            print("[donos] sync orcamento:", repr(e)[:120], flush=True)
    return ok

_PESSOA = {96854: 10210062, 103957: 10928070, 96191: 10134578}
def _pessoa(seller_id):
    if seller_id not in _PESSOA:
        _PESSOA[seller_id] = (_req("GET", "person/professional/%s" % seller_id) or {}).get("person_id")
    return _PESSOA[seller_id]

def _sync_orc(qid, pessoa):
    q = _req("GET", "sales-quotes/" + qid)
    if not isinstance(q, dict) or q.get("description") != "AGUARDANDO QUALIFICAÇÃO DO LEAD" or not pessoa:
        return False
    if q.get("seller_person_id") == pessoa:
        return True
    it = (q.get("items") or [{}])[0]
    ks = ("item_id", "morph_id", "morph_type", "morph_credit", "name", "quantity", "professional_id", "unit_amount",
          "minimum_unit_amount", "sale_price_type", "unit_discount_amount", "nominal_amount", "discount_amount",
          "final_amount", "procedure_id", "teeth_name")
    body = {"buyer_person_id": q["buyer_person_id"], "seller_person_id": pessoa, "description": q["description"],
            "annotation": q.get("annotation"), "quote_date": q["quote_date"], "due_date": q["due_date"],
            "type": q.get("type") or "custom", "items": [{k: it.get(k) for k in ks}], "combos": [], "status": "open",
            "discount_amount": 0, "nominal_amount": 0, "final_amount": 0, "person_balance_withdraw_amount": 0,
            "sale_quote_payment_options": []}
    _req("PUT", "sales-quotes/" + qid, body)
    return True

def _renomeia(pid, novo):
    p = _req("GET", "person/lead/%s" % pid)
    if not isinstance(p, dict) or not p.get("name"):
        return False
    b = dict(p, name=novo, emergency_contacts=p.get("emergency_contacts") or [],
             person_healthcare_companies=p.get("person_healthcare_companies") or [])
    b.pop("first_name", None)
    _req("PUT", "person/lead/%s" % pid, b)
    return (_req("GET", "person/lead/%s" % pid) or {}).get("name") == novo

_PESSOA2SELLER = {10210062: 96854, 10928070: 103957}   # pessoa (orcamento) -> vendedora (oportunidade): Julia, Isadora
_NOME_SELLER = {96854: "julia ignácio", 103957: "isadora rodrigues santos"}
_GANHO_CACHE = {}   # uuid -> (ts, resultado): confere cada Ganho no maximo 1x a cada 6 h

def _ganho_confere(o, cust, f10):
    """01/12: Ganho no nome da fila. Vale a vendedora do ORCAMENTO da oportunidade (nao o provisorio).
    Bate com Julia/Isadora -> passa a oportunidade para ela. Senao -> pendente para o Xandao decidir."""
    import time as _t
    u = o.get("uuid")
    c = _GANHO_CACHE.get(u)
    if c and _t.time() - c[0] < 6 * 3600:
        return c[1] if not c[1].get("trocou") else {}
    res = {}
    base = {"opp": u, "nome": cust.get("name"), "fone": f10, "criada": str(o.get("created_at"))[:10]}
    try:
        qid = o.get("sale_quote_id")
        q = _req("GET", "sales-quotes/" + qid) if qid else None
        if not isinstance(q, dict) or q.get("description") == "AGUARDANDO QUALIFICAÇÃO DO LEAD":
            res = {"pendente": dict(base, motivo="sem orçamento real vinculado à oportunidade")}
        else:
            sid = _PESSOA2SELLER.get(q.get("seller_person_id"))
            if sid:
                res = {"trocou": _troca_dono(o, sid), "para": _NOME_SELLER[sid], "orcamento": qid}
                if not res["trocou"]:
                    res = {"pendente": dict(base, motivo="troca de dono não confirmou no CE")}
            else:
                res = {"pendente": dict(base, motivo="orçamento sem Julia ou Isadora como vendedora", orcamento=qid)}
    except Exception as e:
        res = {"pendente": dict(base, motivo="erro ao ler orçamento: %s" % repr(e)[:80])}
    _GANHO_CACHE[u] = (_t.time(), res)
    return res

def _parse(iso):
    try:
        x = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")[:19])
        return x - dt.timedelta(hours=3) if "Z" in str(iso) or "+00" in str(iso) or "T" in str(iso) else x
    except Exception:
        return None

# 02/12 (Xandao): NAO LEAD COM OPORTUNIDADE. A abertura imediata continua como esta. Quando a analise (IA ou
# botao "Nao e lead") mostra que o contato e fornecedor, parceiro, equipe, teste ou spam e ele tem oportunidade
# viva em LEADS/REATIVACAO (aberta pelo IDM, pela equipe ou pelo gatilho do CE, ex.: link da Bio), o IDM AVISA
# para dar Desqualificado com o motivo. Nao mexe na oportunidade sozinho.
NAO_LEAD = {"fornecedor_parceiro": "Fornecedor / parceiro", "equipe_interna": "Equipe", "teste_interno": "Teste", "spam": "Spam"}

def _etapa(o):
    return (o.get("stage") or {}).get("name") if isinstance(o.get("stage"), dict) else (o.get("stage") or "")

def _nao_leads(db, f10s):
    """{f10: motivo} so para quem a analise diz que NAO e lead. Botao manual vence a IA (manual 'lead' = e lead)."""
    f10s = sorted(set(f for f in f10s if f))
    if not f10s:
        return {}
    man, fichas = {}, {}
    for i in range(0, len(f10s), 100):
        lote = f10s[i:i + 100]
        for s in db.get_all([db.collection("escuta_tipo_manual").document(f) for f in lote]):
            if s.exists:
                man[s.id] = (s.to_dict() or {}).get("tipo")
        for s in db.get_all([db.collection("escuta_leads").document(f) for f in lote]):
            if s.exists:
                fichas[s.id] = s.to_dict() or {}
    out = {}
    for f in f10s:
        ficha = fichas.get(f) or {}
        ia = ficha.get("ia") or {}
        m = man.get(f)
        if m == "lead":
            continue
        tipo = m or ficha.get("tipo_contato") or ia.get("tipo_contato")
        if tipo in NAO_LEAD:
            rotulo = NAO_LEAD[tipo] + (" (marcado pela equipe)" if m else " (análise da IA)")
        elif ficha.get("interno") and not m:
            rotulo = "Contato interno"
        else:
            continue
        resumo = re.split(r"(?<=[.!?])\s", str(ia.get("resumo") or "").strip())[0][:180]
        out[f] = "Não é lead: %s.%s" % (rotulo, (" " + resumo) if resumo else "")
    return out

def rodar(motivo="poll"):
    agora = _sp_now()
    ST.update({"ultima": agora.isoformat(timespec="seconds"), "erro": None, "desqualificar": []})
    try:
        db = _fw._get_db()
        opps, err = _cruz._api_interna_all("api/crm/opportunity?per_page=100&search%5Bstatus%5D=active")
        if err and not opps:
            raise RuntimeError("lista CRM: %s" % err)
        mapa = dict(SELLERS_FIXOS)
        for o in opps or []:
            s = o.get("seller") or {}
            if isinstance(s, dict) and s.get("name") and o.get("seller_id") and o.get("seller_id") != FILA_ID:
                mapa[s["name"].strip().lower()] = o["seller_id"]
        log, fila, trocas, nomes, ganho_pend, desq = [], [], 0, 0, [], []
        def _f10(o):
            c = o.get("customer") or {}
            return _cruz._fone((c.get("phone") or {}).get("number") if isinstance(c.get("phone"), dict) else c.get("phone"))
        ST["erro_nao_lead"] = None
        try:
            nao_lead = _nao_leads(db, [_f10(o) for o in opps or []
                                       if (o.get("pipeline_name") or (o.get("pipeline") or {}).get("name") or "").upper().startswith(PIPES)
                                       and not o.get("is_discarded")
                                       and not str(_etapa(o)).lower().startswith(("perdido", "desqualific", "ganho"))])
        except Exception as e:
            nao_lead = {}
            ST["erro_nao_lead"] = repr(e)[:150]
        for o in opps or []:
            pipe = (o.get("pipeline_name") or (o.get("pipeline") or {}).get("name") or "").upper()
            if not pipe.startswith(PIPES) or o.get("is_discarded"):
                continue
            cust = o.get("customer") or {}
            ph = (cust.get("phone") or {}).get("number") if isinstance(cust.get("phone"), dict) else cust.get("phone")
            f10 = _cruz._fone(ph)
            eh_nao_lead = bool(f10 and f10 in nao_lead and not str(_etapa(o)).lower().startswith(("perdido", "desqualific", "ganho")))
            if eh_nao_lead:
                s_ = o.get("seller") or {}
                desq.append({"opp": o["uuid"], "nome": cust.get("name"), "fone": f10, "telefone": ph, "pipeline": pipe,
                             "etapa": _etapa(o), "dona": (s_.get("name") if isinstance(s_, dict) else None) if o.get("seller_id") != FILA_ID else "Sem dona (fila)",
                             "motivo": nao_lead[f10], "criada": str(o.get("created_at"))})
            # nome padrao
            if cust.get("entity_type") == "lead" and o.get("customer_id"):
                novo = _nome_padrao(cust.get("name"), ph)
                if novo and novo != cust.get("name") and nomes < MAX_TROCAS:
                    try:
                        if _renomeia(o["customer_id"], novo):
                            nomes += 1
                            log.append({"tipo": "nome", "de": cust.get("name"), "para": novo, "fone": f10})
                    except Exception as e:
                        log.append({"tipo": "nome_erro", "fone": f10, "erro": repr(e)[:120]})
            # orcamento provisorio para toda oportunidade NOVA de lead sem orcamento (gatilho do CE, equipe ou IDM)
            if not o.get("sale_quote_id") and str(o.get("created_at") or "")[:19] >= os.environ.get("ABERTURA_DESDE", "2026-11-26T22:00:00"):
                try:
                    import abertura as _ab
                    _req("POST", "sales-quotes", _ab.orcamento_form(o.get("customer_id"), _pessoa(o.get("seller_id")) or 10134578, o.get("id")))
                    log.append({"tipo": "orcamento", "opp": o["uuid"], "nome": cust.get("name")})
                except Exception as e:
                    log.append({"tipo": "orcamento_erro", "opp": o["uuid"], "erro": repr(e)[:120]})
            if o.get("seller_id") != FILA_ID:
                continue
            # 01/12 (Xandao): fila = SO oportunidade em andamento. Perdido e Desqualificado ficam onde estao
            # (fora da fila, sem trocar dono). Ganho: o dono tem que BATER com a vendedora do orcamento.
            etapa = (o.get("stage") or {}).get("name") if isinstance(o.get("stage"), dict) else (o.get("stage") or "")
            if not _cruz.opp_viva(pipe, etapa) and not (pipe.startswith("REATIV") and not str(etapa).lower().startswith(("perdido", "desqualific", "ganho"))):
                if str(etapa).lower().startswith("ganho"):
                    r_g = _ganho_confere(o, cust, f10)
                    if r_g.get("trocou"):
                        trocas += 1
                        log.append({"tipo": "dono_ganho", "opp": o["uuid"], "nome": cust.get("name"), "fone": f10,
                                    "para": r_g.get("para"), "orcamento": r_g.get("orcamento")})
                    elif r_g.get("pendente"):
                        ganho_pend.append(r_g["pendente"])
                continue
            sid = _quem_atendeu(db, f10, o.get("created_at"), mapa) if f10 else None
            if sid and trocas < MAX_TROCAS:
                try:
                    if _troca_dono(o, sid):
                        trocas += 1
                        nome_v = next((k for k, v in mapa.items() if v == sid), str(sid))
                        log.append({"tipo": "dono", "opp": o["uuid"], "nome": cust.get("name"), "fone": f10,
                                    "pipeline": pipe, "para": nome_v})
                        continue
                except Exception as e:
                    log.append({"tipo": "dono_erro", "opp": o["uuid"], "erro": repr(e)[:120]})
            if eh_nao_lead:
                continue   # nao lead nao e "lead sem resposta": vai so para a lista de desqualificar
            cri = _parse(o.get("created_at"))
            mins = int((agora - cri).total_seconds() / 60) if cri else None
            fila.append({"opp": o["uuid"], "nome": cust.get("name"), "fone": f10, "telefone": ph, "pipeline": pipe,
                         "etapa": (o.get("stage") or {}).get("name"), "min_na_fila": mins,
                         "criada": str(o.get("created_at"))})
        db.collection("escuta_fila").document("atual").set({"itens": fila, "gerado_em": agora.isoformat(timespec="seconds"),
                                                            "ganho_sem_vendedora": ganho_pend, "desqualificar": desq})
        if log:
            ref = db.collection("escuta_donos").document(agora.date().isoformat())
            s = ref.get()
            ant = (s.to_dict() or {}).get("itens", []) if s.exists else []
            ref.set({"itens": (ant + [dict(x, em=agora.isoformat(timespec="seconds")) for x in log])[-800:]})
        avisos = _avisos(db, fila, agora)
        try:
            avisos += _avisos_desq(db, desq, agora)
        except Exception as e:
            ST["erro_nao_lead"] = "aviso: " + repr(e)[:150]
        ST.update({"ok": True, "trocas": trocas, "nomes": nomes, "fila": len(fila), "avisos": avisos,
                   "desqualificar": [{k: x.get(k) for k in ("nome", "telefone", "pipeline", "dona", "motivo")} for x in desq]})
        if trocas or nomes:
            print("[donos] trocas=%d nomes=%d fila=%d" % (trocas, nomes, len(fila)), flush=True)
        return dict(ST)
    except Exception as e:
        import traceback; traceback.print_exc()
        ST.update({"ok": False, "erro": repr(e)[:200]})
        print("[donos] erro:", repr(e)[:200], flush=True)
        return dict(ST)

def _avisos(db, fila, agora):
    import diario as _d
    import cadencia as _cad
    fones = [v for k, v in _cad.FONES.items() if k in ("julia", "isadora")]
    if not fones:
        return 0
    enviados = 0
    ref = db.collection("escuta_fila").document("avisos")
    s = ref.get()
    feitos = set((s.to_dict() or {}).get("opps", [])) if s.exists else set()
    hoje = agora.date().isoformat()
    resumo_feito = ((s.to_dict() or {}).get("resumo_dia") == hoje) if s.exists else False
    comercial = 9 <= agora.hour < 20
    novos = [x for x in fila if x["opp"] not in feitos and 15 <= (x.get("min_na_fila") or 0) <= 24 * 60]   # so lead recente; historico vai pro Atencao agora
    if agora.hour == 9 and agora.minute >= 15 and not resumo_feito:
        # 9h15: resumo do que chegou fora do horario e segue na fila
        if fila:
            txt = ["⏰ Jarbas: leads na FILA sem dona (chegaram fora do horário ou ninguém respondeu):"]
            for x in fila[:15]:
                txt.append("• %s · %s · %s" % (x.get("nome") or "?", x.get("telefone") or "", x.get("pipeline")))
            txt.append("Quem responder primeiro vira a dona.")
            for f in fones:
                _d.enviar("\n".join(txt), f)
            enviados += 1
            feitos.update(x["opp"] for x in fila)
        resumo_feito = True
        novos = []
    if os.environ.get("DONOS_AVISOS", "1") == "1" and comercial and novos:
        txt = ["🚨 Jarbas: lead sem resposta há mais de 15 min (na fila, sem dona):"]
        for x in novos[:10]:
            txt.append("• %s · %s · %s · %s min" % (x.get("nome") or "?", x.get("telefone") or "", x.get("pipeline"), x.get("min_na_fila")))
        txt.append("Quem responder primeiro vira a dona.")
        for f in fones:
            _d.enviar("\n".join(txt), f)
        enviados += 1
        feitos.update(x["opp"] for x in novos)
    ref.set({"opps": sorted(feitos)[-2000:], "resumo_dia": hoje if resumo_feito else (s.to_dict() or {}).get("resumo_dia") if s.exists else None})
    return enviados

def _avisos_desq(db, desq, agora):
    """WhatsApp da Julia e da Isadora, 1x por oportunidade, so no horario comercial (fora dele espera)."""
    if os.environ.get("DESQ_AVISOS", "1") != "1" or not desq or not (9 <= agora.hour < 20):
        return 0
    import diario as _d
    import cadencia as _cad
    fones = [v for k, v in _cad.FONES.items() if k in ("julia", "isadora")]
    if not fones:
        return 0
    ref = db.collection("escuta_fila").document("avisos_desq")
    s = ref.get()
    feitos = set((s.to_dict() or {}).get("opps", [])) if s.exists else set()
    novos = [x for x in desq if x["opp"] not in feitos]
    if not novos:
        return 0
    txt = ["🚫 Jarbas: oportunidade aberta para quem NÃO é lead. Coloque em *Desqualificado* no CE com o motivo abaixo:"]
    lote = novos[:30]   # tudo numa mensagem so, para nao repetir aviso a cada 2 min no primeiro dia
    for x in lote:
        txt.append("• %s · %s · %s · dona: %s\n  Motivo: %s" % (x.get("nome") or "?", x.get("telefone") or "", x.get("pipeline"),
                                                           x.get("dona") or "?", x.get("motivo")))
    txt.append("Se for lead de verdade, NÃO desqualifique e avise o Xandão (a análise errou).")
    res = []
    for f in fones:   # cada envio no seu try: timeout num numero nao faz o outro receber de novo
        try:
            res.append(_d.enviar("\n".join(txt), f) or {})
        except Exception as e:
            res.append({"ok": False, "erro": repr(e)[:80]})
    if not any(r.get("ok") for r in res):   # nada saiu: nao marca, tenta de novo no proximo ciclo
        raise RuntimeError("aviso desq nao saiu: %s" % "; ".join(str(r.get("erro")) for r in res)[:150])
    feitos.update(x["opp"] for x in lote)
    ref.set({"opps": sorted(feitos)[-2000:]})
    return 1

def iniciar(sched):
    if sched is None or os.environ.get("DONOS_ON", "1") == "0":
        return
    sched.add_job(lambda: rodar("poll"), "interval", minutes=2)
    try:   # 02/12: /saude mostra a lista de nao lead com oportunidade
        import coletor as _col
        _col.registrar_extra("donos", lambda: {k: ST.get(k) for k in ("ultima", "ok", "erro", "fila", "desqualificar", "erro_nao_lead")})
    except Exception as e:
        print("[donos] saude:", repr(e)[:100], flush=True)
    print("[donos] agendado a cada 2 min", flush=True)
