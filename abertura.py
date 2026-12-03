# -*- coding: utf-8 -*-
"""
IDM - ETAPA 2 (26/11/2026, aprovado pelo Xandao): ABERTURA AUTOMATICA EM TEMPO REAL.
Gatilhos: webhook do TimTim (segundos), radar da CliniChat (1 min) e varredura de seguranca (2 min).
Para cada lead NOVO (conversa iniciada depois de ABERTURA_DESDE):
  - frase/clique identificado (anuncio, Bio, Site, Direct, reativacao) -> abre na hora;
  - sem frase -> abre quando a IA da ficha disser que e lead, ou no limite de 2 h ("origem nao informada");
  - cliente que ja comprou, fornecedor, equipe, ruido -> nao abre.
Abre: cadastro de Lead (nome padrao) vinculado ao chat -> oportunidade COM orcamento provisorio na mesma
chamada -> etiquetas. Funil: frase de reativacao -> REATIVACAO (Respondeu); resto -> LEADS (Entrada).
Dona inicial: fila (Alexandre); a etapa 1 (donos.py) passa para quem responder.
Nunca duplica: registro em escuta_abertura/{fone} + consulta das oportunidades ativas da pessoa.
Campanha nova (TimTim) -> registro em escuta_campanhas + aviso ao Xandao.
Conciliacao: lead de anuncio sem oportunidade ha 15 min -> alerta na /saude (vigia).
"""
import os, re, json, threading, datetime as dt
import firebase_writer as _fw
import motor_cruzamento as _cruz
import donos as _don

DESDE = os.environ.get("ABERTURA_DESDE", "2026-11-26T22:00:00")   # UTC: so conversas novas a partir do deploy
LIMITE_MIN = 120
FILA_SELLER, FILA_PESSOA = 96191, 10134578
PIPE_LEADS, ST_ENTRADA = 6342, 41311
PIPE_REAT, ST_RESPONDEU = 7547, 50235
PLACEHOLDER = "c5d578d1-43e0-4a2b-9e22-cdf489caef88"
TAG = {"trafego": "0eb71244-31a9-40c7-b8c1-423bca594e30", "posop": "0aee1e4e-46f4-4ba2-97c4-1bf469192580",
       "flacidez": "9e523a2e-09ac-4660-b7ef-40b48f242bb8", "bio": "584b7469-39ff-457d-bc48-de474a4e2283",
       "instagram": "83f99be8-23e6-43b4-820b-a63beca7770c", "site": "f34a71f8-9fc2-4091-8db4-5824185b7ad8",
       "ia": "b0148143-d759-4cf7-be36-b8a93410138b", "google": "7c5ec375-2faa-4893-8022-c78ca84de532",
       "indicacao": "4e07cb93-23a7-4a02-ac6d-fcc7683d85e8"}
ORIGEM_ID = {"trafego": 587936, "bio": 447442, "site": 447251, "instagram": 392728, "google": 392726,
             "indicacao": 392727, "ia": 591831, "relacionamento": 446955}
_RG_COD = {"Tráfego Pago": "trafego", "Página Bio": "bio", "Site": "site", "Instagram": "instagram", "Google": "google",
           "Indicação": "indicacao", "IA (ChatGPT)": "ia", "Relacionamento Dayane": "relacionamento"}
_REAT = re.compile(r"quero entender se meu p[oó]s", re.I)
_FLAC = re.compile(r"flacidez", re.I)
_POS = re.compile(r"p[oó]s[\s-]*operat|cirurgi|lipo|abdominoplast|mamoplast|operad", re.I)
FORA = {"fornecedor_parceiro", "teste_interno", "equipe_interna", "spam", "sem_telefone"}
ST = {"ultima": None, "abertas": 0, "erros": 0, "ultimo_erro": None, "alertas": []}
_LOCK = threading.Lock()

def _now_utc():
    return dt.datetime.utcnow()

def item_placeholder():
    return {"item_id": "consultation:" + PLACEHOLDER, "morph_id": PLACEHOLDER, "morph_type": "consultation",
            "morph_credit": False, "name": "AGUARDANDO QUALIFICAÇÃO DO LEAD", "quantity": 1, "professional_id": None,
            "unit_amount": 0, "minimum_unit_amount": 0, "sale_price_type": "fixed", "unit_discount_amount": 0,
            "nominal_amount": 0, "discount_amount": 0, "final_amount": 0, "procedure_id": None, "teeth_name": None}

def orcamento_form(buyer, seller_person, opp_id=None):
    hoje = (_now_utc() - dt.timedelta(hours=3)).date()
    f = {"buyer_person_id": buyer, "seller_person_id": seller_person, "description": "AGUARDANDO QUALIFICAÇÃO DO LEAD",
         "annotation": "Orçamento provisório criado pelo Jarbas (IDM). Substituir pelos itens reais após a Avaliação.",
         "quote_date": hoje.isoformat(), "due_date": (hoje + dt.timedelta(days=30)).isoformat(), "type": "custom",
         "items": [item_placeholder()], "combos": [], "status": "open", "discount_amount": 0, "nominal_amount": 0,
         "final_amount": 0, "person_balance_withdraw_amount": 0, "sale_quote_payment_options": []}
    if opp_id:
        f["crm_opportunity_id"] = opp_id
    return f

def _msgs(db, f10):
    out = []
    for col in db.collection("escuta_conversas").document(f10).collections():
        for m in col.stream():
            d = m.to_dict() or {}
            out.append((str(d.get("data") or ""), d.get("de"), d.get("texto") or ""))
    out.sort()
    return out

def _origem(txt1, todos_lead, ad):
    """-> (codigo, imediato)"""
    if ad:
        return "trafego", True
    if _REAT.search(txt1 or ""):
        return "trafego", True
    cod = _cruz._classifica_origem(txt1 or "", {})
    if cod == "trafego_pago" or _FLAC.search(txt1 or "") and "quero saber mais" in (txt1 or "").lower():
        return "trafego", True
    m = {"organico_bio": "bio", "organico_site": "site", "organico_instagram": "instagram"}
    if cod in m:
        return m[cod], True
    junto = " ".join(todos_lead).lower()
    c2 = _cruz._classifica_origem(junto, {})
    if c2 == "organico_google":
        return "google", False
    if c2 == "relacionamento_indicacao":
        return "indicacao", False
    if re.search(r"chat ?gpt|intelig.ncia artificial|\bgemini\b|\bia\b", junto):
        return "ia", False
    if c2 == "trafego_pago":
        return "trafego", False
    return None, False

def _tags(cod, txt_lead, camp):
    t = []
    tc = tag_campanha(camp)
    if tc:
        t.append(tc)
    if cod in TAG and cod != "posop":
        t.append(TAG[cod])
    if _FLAC.search(txt_lead) or "CAM 11" in (camp or ""):
        t.append(TAG["flacidez"])
    if _POS.search(txt_lead) or _REAT.search(txt_lead) or re.search(r"CAM 0[89]|CAM 10|ESCALA", camp or ""):
        t.append(TAG["posop"])
    return list(dict.fromkeys(t))

def processar(f10, motivo="radar", ad=None, telefone=None, nome=None, forcar=False):
    """Avalia 1 telefone (DDD+8). Idempotente."""
    if not f10:
        return {"ok": False, "motivo": "sem fone"}
    with _LOCK:
        db = _fw._get_db()
        reg = db.collection("escuta_abertura").document(f10)
        r0 = reg.get()
        if r0.exists and (r0.to_dict() or {}).get("opp"):
            return {"ok": True, "motivo": "ja aberto"}
        conv = db.collection("escuta_conversas").document(f10).get().to_dict() or {}
        chegada = str(conv.get("primeira_chegada") or "")
        if not forcar and chegada and chegada[:19] < DESDE:
            return {"ok": True, "motivo": "conversa anterior ao corte"}
        ficha = db.collection("escuta_leads").document(f10).get().to_dict() or {}
        man = (db.collection("escuta_tipo_manual").document(f10).get().to_dict() or {}).get("tipo")
        ia = ficha.get("ia") or {}
        tipo = man or ficha.get("tipo_contato") or ia.get("tipo_contato")
        if tipo in FORA or ficha.get("interno"):
            return {"ok": True, "motivo": "nao e lead (%s)" % tipo}
        if (ficha.get("identidade") or _cruz.classifica_identidade(f10)) == "cliente":
            return {"ok": True, "motivo": "cliente da base"}
        ms = _msgs(db, f10)
        lead_txts = [t for _, de, t in ms if de == "lead" and t]
        txt1 = lead_txts[0] if lead_txts else (ficha.get("primeira_msg_lead") or "")
        if txt1 and (_cruz._RUIDO.search(txt1) or _cruz._FORN.search(txt1)):
            return {"ok": True, "motivo": "ruido/fornecedor"}
        camp = (ad or {}).get("campaign_name")
        cod, imediato = _origem(txt1, lead_txts, ad)
        try:   # 03/12: regra unica de origem (ORIGEM_REGRA=1); anuncio rastreado em tempo real continua valendo
            import origem_regra as _rg
            if _rg.usar() and not ad:
                _ovr = db.collection("mkt_origem_override").document(f10).get().to_dict() or {}
                _r = _rg.decide(ficha, ms, _ovr, None, man, primeira=True)
                cod = _RG_COD.get(_r.get("origem"))
                imediato = _r.get("forca") in ("forte", "gestao")
        except Exception as _erg:
            print("[abertura] regra unica:", repr(_erg)[:120], flush=True)
        if not imediato:
            ia_lead = (ia.get("tipo_contato") == "lead") or tipo == "lead"
            idade = None
            try:
                idade = (_now_utc() - dt.datetime.fromisoformat(chegada.replace("Z", "")[:19])).total_seconds() / 60
            except Exception:
                pass
            if not ia_lead and not (idade is not None and idade >= LIMITE_MIN):
                return {"ok": True, "motivo": "aguardando IA ou 2h", "idade_min": idade}
        fone_e164 = telefone or conv.get("fone_raw") or ""
        if not fone_e164.startswith("+"):
            fone_e164 = "+55" + re.sub(r"\D", "", fone_e164)[-11:] if fone_e164 else ""
        try:
            res = _abrir(db, f10, fone_e164, nome or conv.get("nome"), cod, _tags(cod, " ".join(lead_txts), camp),
                         _REAT.search(txt1 or "") is not None, camp, motivo)
            reg.set(dict(res, em=_now_utc().isoformat() + "Z", motivo=motivo, origem=cod, campanha=camp), merge=True)
            if res.get("criada"):
                ST["abertas"] += 1
            return res
        except Exception as e:
            ST["erros"] += 1
            ST["ultimo_erro"] = repr(e)[:200]
            print("[abertura] erro %s: %r" % (f10[-4:], e), flush=True)
            return {"ok": False, "erro": repr(e)[:200]}

def _abrir(db, f10, fone_e164, nome, cod, tags, reat, camp, motivo):
    q = re.sub(r"\D", "", fone_e164)[-9:]
    ach = _don._req("GET", "person?per_page=5&sort_column=name&sort_direction=asc&search%5Bterm%5D=" + q)
    pessoas = [p for p in (ach.get("data") or []) if q in re.sub(r"\D", "", str(p.get("phone") or ""))]
    pid = pessoas[0]["id"] if pessoas else None
    if pid:
        ops = _don._req("GET", "crm/opportunity?per_page=25&search%5Bstatus%5D=active&search%5Blead%5D%5B%5D=" + str(pid))
        vivas = [o for o in (ops.get("data") or []) if not o.get("is_discarded")
                 and str(o.get("pipeline_name") or "").upper().startswith(("LEADS", "REATIV"))]
        if vivas:
            o = vivas[0]
            if tags:
                _don._req("PATCH", "person/tags", {"batch_mode": "add", "tags": tags, "person_ids": [str(pid)]})
            if not o.get("sale_quote_id"):
                _don._req("POST", "sales-quotes", orcamento_form(pid, FILA_PESSOA, o.get("id")))
            return {"ok": True, "opp": o.get("uuid"), "criada": False, "pessoa": pid, "obs": "ja existia (completada)"}
    if not pid:
        nm = _don._nome_padrao(nome or "", fone_e164) or (nome or "").strip() or _don._nome_padrao("", fone_e164)
        body = {"origin_id": ORIGEM_ID.get(cod), "referral_person_id": None, "custom_fields_values": [], "name": nm,
                "annotation": None, "active": True, "document": None, "email": None,
                "phone": {"type": "mobile", "phone_type": "mobile", "category": "billing", "number": fone_e164, "country": "BR"},
                "address": None, "contacts": [], "emergency_contacts": [], "person_healthcare_companies": [], "documents": [],
                "file": None, "avatar_id": None, "date_birth": None, "marital_status": None, "occupation": None, "sex": None,
                "attachments": [], "tags_uuids": tags}
        p = _don._req("POST", "person/lead", body)
        pid = p.get("person_id") or p.get("id")
        _don._req("PATCH", "person/clini-chat-sync", {"person_id": pid, "clini_chat_avatar_id": None,
                                                     "phone": {"number": fone_e164, "country": "BR"}})
    if tags:
        _don._req("PATCH", "person/tags", {"batch_mode": "add", "tags": tags, "person_ids": [str(pid)]})
    rot = {"trafego": "Tráfego pago", "bio": "Orgânico Bio", "site": "Orgânico Site", "instagram": "Orgânico Instagram",
           "google": "Google", "indicacao": "Indicação", "ia": "IA", "relacionamento": "Relacionamento Dayane"}.get(cod, "Origem não informada")
    titulo = ("%s%s" % (rot, (" · " + camp) if camp else ""))[:120]
    o = _don._req("POST", "crm/opportunity", {
        "title": titulo, "customer_id": pid, "crm_pipeline_id": PIPE_REAT if reat else PIPE_LEADS,
        "crm_pipeline_stage_id": ST_RESPONDEU if reat else ST_ENTRADA, "seller_id": FILA_SELLER,
        "origin_id": ORIGEM_ID.get(cod), "priority": 3, "amount": 0,
        "observations": "Aberta pelo Jarbas (IDM) em tempo real (%s). Origem: %s." % (motivo, rot),
        "expected_close_date": None, "tags_uuids": tags, "sale_quote_form": orcamento_form(pid, FILA_PESSOA)})
    chk = _don._req("GET", "crm/opportunity/" + o["uuid"])
    if not chk.get("sale_quote_id"):
        _don._req("POST", "sales-quotes", orcamento_form(pid, FILA_PESSOA, chk.get("id")))
    print("[abertura] aberta %s %s %s" % (f10[-4:], rot, "REATIV" if reat else "LEADS"), flush=True)
    return {"ok": True, "opp": o["uuid"], "criada": True, "pessoa": pid, "funil": "REATIVAÇÃO" if reat else "LEADS"}

# ---------------------------------------------------------------- gatilhos
def hook_radar(ccs):
    alvos = []
    for c in ccs or []:
        ct = c.get("contact") or {}
        if ct.get("type") == "professional":
            continue
        f = _cruz._fone(ct.get("phone") or c.get("identifier"))
        if f:
            alvos.append((f, ct.get("phone"), ct.get("name")))
    if alvos:
        threading.Thread(target=lambda: [processar(f, "radar", telefone=p, nome=n) for f, p, n in alvos], daemon=True).start()

def hook_tintim(evt, body):
    lead = body.get("lead") or body
    ad = lead.get("ad") or body.get("ad") or {}
    ph = lead.get("phone") or body.get("phone")
    f = _cruz._fone(ph)
    if ad.get("campaign_name"):
        try:
            _registra_campanha(ad, body)
        except Exception as e:
            print("[abertura] campanha erro:", repr(e)[:120], flush=True)
    if evt in ("lead.create", "message.create", "lead_source.update") and f and ad.get("campaign_name"):
        def _go():
            import time
            for _ in range(6):        # espera a conversa chegar no banco (radar 1 min)
                r = processar(f, "tintim", ad=ad, telefone=("+" + re.sub(r"\D", "", str(ph))) if ph else None, nome=lead.get("name"))
                if r.get("motivo") != "aguardando IA ou 2h":
                    return
                time.sleep(30)
        threading.Thread(target=_go, daemon=True).start()

def chave_campanha(nome):
    """Mesma campanha mesmo se o marketing mudar o orcamento no nome (R$40/45/50) ou o texto entre parenteses."""
    n = re.sub(r"\(.*?\)", "", nome or "")
    n = re.sub(r"R\$\s*\d+", "", n)
    return re.sub(r"[^a-z0-9]+", "-", n.lower()).strip("-")[:120]

_SERV = [(re.compile(r"flacidez", re.I), "flacidez"), (re.compile(r"p[oó]s[\s-]*operat|cirurgi|caminho certo|lipo", re.I), "posop")]

def _servico(frase, nome_camp):
    """Etiqueta de servico da campanha, decidida sozinha pela frase (e nome). Cria a etiqueta no CE se faltar."""
    txt = "%s %s" % (frase or "", nome_camp or "")
    for rx, k in _SERV:
        if rx.search(txt):
            return TAG[k], k
    m = re.search(r"(?:tratamento|procedimento)s?\s+(?:para|de)\s+([a-zà-ÿ ]{3,30})", frase or "", re.I)
    if not m:
        return None, None
    nome = "Lead " + m.group(1).strip().title()
    ach = _don._req("GET", "tag?per_page=100")
    for t in ach.get("data") or []:
        if (t.get("label") or "").strip().lower() == nome.lower():
            return t.get("uuid"), nome
    t = _don._req("POST", "tag", {"label": nome, "color": "beige"})
    return t.get("uuid"), nome

def _registra_campanha(ad, body):
    db = _fw._get_db()
    nome = ad.get("campaign_name")
    slug = chave_campanha(nome)
    ref = db.collection("escuta_campanhas").document(slug)
    s = ref.get()
    msg = None   # 28/11: frase vem SO do Meta (meta_monitor); mensagem de lead nunca vira frase de campanha
    anuncio = ad.get("ad_name")
    d = (s.to_dict() or {}) if s.exists else {}
    nova = not s.exists
    anuncios = set(d.get("anuncios") or ([d.get("anuncio")] if d.get("anuncio") else []))
    anuncio_novo = bool(anuncio) and anuncio not in anuncios and not nova
    upd = {}
    if nova:
        upd.update({"nome": nome, "tipo": "remarketing" if re.search(r"rmkt|reativa", nome, re.I) else "captacao",
                    "visto_em": _now_utc().isoformat() + "Z"})
    if msg and not d.get("frase"):
        upd["frase"] = msg[:200]
    if not d.get("etiqueta_uuid") and (msg or d.get("frase")):
        try:
            uid, rot = _servico(msg or d.get("frase"), nome)
            if uid:
                upd.update({"etiqueta_uuid": uid, "etiqueta_servico": rot})
        except Exception as e:
            print("[abertura] etiqueta campanha:", repr(e)[:120], flush=True)
    if anuncio:
        anuncios.add(anuncio)
        upd["anuncios"] = sorted(a for a in anuncios if a)
    if upd:
        ref.set(upd, merge=True)
    if nova or anuncio_novo:   # 28/11: nome novo no TimTim so dispara uma leitura imediata do Meta (quem decide e o Meta)
        try:
            import meta_monitor as _mm
            threading.Thread(target=lambda: _mm.rodar("tintim"), daemon=True).start()
        except Exception:
            pass
    if False and (nova or anuncio_novo):   # 28/11: aviso de campanha/anuncio novo saiu daqui; quem avisa e o meta_monitor (fonte Meta)
        tipo = upd.get("tipo") or d.get("tipo")
        rot = upd.get("etiqueta_servico") or d.get("etiqueta_servico") or "a definir pela 1ª frase"
        txt = ("📣 Jarbas: %s no ar.\nCampanha: %s (%s)\nAnúncio: %s\nFrase: \"%s\"\nJá cadastrei no IDM e no CRM; os leads entram com oportunidade, orçamento provisório e etiquetas (Trafego Pago Meta + %s). Nada para você fazer."
               % ("Campanha NOVA" if nova else "Anúncio novo", nome, tipo, anuncio or "?", (msg or d.get("frase") or "?")[:120], rot))
        try:
            import diario as _d
            _d.enviar(txt)
        except Exception:
            pass

def tag_campanha(camp):
    if not camp:
        return None
    try:
        d = _fw._get_db().collection("escuta_campanhas").document(chave_campanha(camp)).get()
        return (d.to_dict() or {}).get("etiqueta_uuid") if d.exists else None
    except Exception:
        return None

def varredura():
    """2 min: lead que aguarda IA/2h + conciliacao TimTim x CRM."""
    db = _fw._get_db()
    agora = _now_utc()
    try:
        d = db.collection("escuta_indice").document("conversas").get().to_dict() or {}
        it = d.get("itens") or []
        if isinstance(it, str):
            it = json.loads(it)
        for x in it:
            ct = x.get("contact") or {}
            if ct.get("type") == "professional":
                continue
            cri = str(x.get("createdAt") or (x.get("conversation") or {}).get("createdAt") or "")
            if cri[:19] < DESDE:
                continue
            f = _cruz._fone(ct.get("phone"))
            if f:
                processar(f, "varredura", telefone=ct.get("phone"), nome=ct.get("name"))
    except Exception as e:
        ST["ultimo_erro"] = "varredura: " + repr(e)[:150]
    # conciliacao: lead de anuncio (TimTim) sem oportunidade ha 15 min
    alertas = []
    try:
        desde = (agora - dt.timedelta(hours=24)).isoformat()
        for s in db.collection("escuta_tintim").where("recebido_em", ">=", max(desde, DESDE)).stream():
            x = s.to_dict() or {}
            if x.get("evento") != "lead.create":
                continue
            b = x.get("payload") or {}
            lead = b.get("lead") or b
            f = _cruz._fone(lead.get("phone") or x.get("phone"))
            if not f:
                continue
            r = db.collection("escuta_abertura").document(f).get()
            if r.exists and (r.to_dict() or {}).get("opp"):
                continue
            mins = (agora - dt.datetime.fromisoformat(str(x.get("recebido_em")).replace("Z", "")[:19])).total_seconds() / 60
            if mins >= 3:
                rr = processar(f, "conciliacao", ad=(lead.get("ad") or None), telefone=("+" + re.sub(r"\D", "", str(lead.get("phone") or ""))) or None, nome=lead.get("name"))
                if rr.get("opp"):
                    continue
                # 02/12: quem a analise ja disse que nao e lead (fornecedor, spam, cliente da base) nao vira alerta
                if str(rr.get("motivo") or "").startswith(("nao e lead", "ruido/fornecedor", "cliente da base")):
                    continue
            if mins >= 15:
                alertas.append({"fone": f, "nome": lead.get("name"), "min": int(mins),
                                "campanha": (lead.get("ad") or {}).get("campaign_name")})
    except Exception as e:
        ST["ultimo_erro"] = "conciliacao: " + repr(e)[:150]
    ST.update({"ultima": agora.isoformat() + "Z", "alertas": alertas})
    return dict(ST)

def saude():
    return {k: ST.get(k) for k in ("ultima", "abertas", "erros", "ultimo_erro")} | {"sem_oportunidade": ST.get("alertas"), "agenda": dict(ST_AG)}

def iniciar(sched):
    if os.environ.get("ABERTURA_ON", "1") == "0":
        return
    import coletor as _col
    _col.NOVIDADE_HOOKS.append(hook_radar)
    _col.registrar_extra("abertura", saude)
    if sched is not None:
        sched.add_job(varredura, "interval", minutes=2)
        iniciar_agenda(sched)
    print("[abertura] ligada (radar + tintim + varredura 2 min), desde %s" % DESDE, flush=True)

# ---------------------------------------------------------------- 26/11 noite: AGENDA (aprovado pelo Xandao)
# Horario marcado na agenda para quem NAO e cliente e NAO tem oportunidade ativa -> abre oportunidade em
# LEADS > Agendamento com orcamento provisorio. Fora: laser, unhas, cortesia/teste, sessao de pacote (credito),
# cliente da base, cancelado. So eventos NOVOS: a 1a rodada so memoriza o que ja existe (sem retroativo).
ST_AGENDAMENTO = 43890
_AG_FORA = re.compile(r"depila|laser|unha|manicure|pedicure|cortesia|teste|poltrona|retoque", re.I)
ST_AG = {"ultima": None, "abertas": 0, "puladas": 0, "erro": None, "semeado": None}

def _ag_skip(det, nomes):
    if nomes and all(_AG_FORA.search(n or "") for n in nomes):
        return "laser/unhas/cortesia"
    if any(i.get("morph_credit") for i in (det.get("items") or [])):
        return "sessao de pacote"
    return None

def varredura_agenda():
    db = _fw._get_db()
    if not db:
        return
    hoje = (_now_utc() - dt.timedelta(hours=3)).date()
    ini, fim = hoje - dt.timedelta(days=1), hoje + dt.timedelta(days=120)
    try:
        d = _don._req("GET", "calendar/fc-events?start=%s+00%%3A00%%3A00&end=%s+00%%3A00%%3A00&filters%%5Btype%%5D=all"
                      % (ini.isoformat(), fim.isoformat()))
        evs = [e for e in (d.get("events") or []) if e.get("type") == "consultation" and e.get("uuid")]
        ref = db.collection("escuta_agenda_vista").document("estado")
        s = ref.get()
        vistos = set((s.to_dict() or {}).get("uuids") or []) if s.exists else set()
        if not s.exists:
            ref.set({"uuids": sorted(e["uuid"] for e in evs), "semeado_em": _now_utc().isoformat() + "Z"})
            ST_AG.update({"ultima": _now_utc().isoformat() + "Z", "semeado": len(evs)})
            return
        novos = [e for e in evs if e["uuid"] not in vistos]
        log = db.collection("escuta_abertura_agenda")
        feitos = set()
        for e in novos[:20]:
            x = e.get("extendedProps") or {}
            vistos.add(e["uuid"])
            nomes = [c.get("name") for c in (x.get("consultationTypes") or [])]
            motivo = None
            if x.get("status") == "canceled":
                motivo = "cancelado"
            det = {}
            if not motivo:
                det = _don._req("GET", "event/" + e["uuid"])
                det = det.get("data", det) if isinstance(det, dict) else {}
                motivo = _ag_skip(det, nomes)
            pid = (x.get("patient") or {}).get("id")
            f10 = None
            if not motivo and pid:
                p = _don._req("GET", "person/%s" % pid)
                f10 = _cruz._fone(str(((p or {}).get("phone") or {}).get("number") or ""))
                if f10 and _cruz.classifica_identidade(f10) == "cliente":
                    motivo = "cliente da base"
            if not motivo and pid:
                ops = _don._req("GET", "crm/opportunity?per_page=25&search%5Bstatus%5D=active&search%5Blead%5D%5B%5D=" + str(pid))
                if [o for o in (ops.get("data") or []) if not o.get("is_discarded")]:
                    motivo = "ja tem oportunidade ativa"
            if not pid:
                motivo = motivo or "sem paciente"
            if not motivo and pid in feitos:
                motivo = "ja aberta nesta rodada"
            if motivo:
                ST_AG["puladas"] += 1
                log.document(e["uuid"]).set({"paciente": e.get("title"), "servicos": nomes, "data": e.get("start"),
                                             "acao": "pulado", "motivo": motivo, "em": _now_utc().isoformat() + "Z"})
                continue
            serv = ", ".join(n for n in nomes if n)[:80] or "serviço"
            o = _don._req("POST", "crm/opportunity", {
                "title": ("Agendado · %s" % serv)[:120], "customer_id": pid, "crm_pipeline_id": PIPE_LEADS,
                "crm_pipeline_stage_id": ST_AGENDAMENTO, "seller_id": FILA_SELLER, "origin_id": None, "priority": 3,
                "amount": 0, "observations": "Aberta pelo Jarbas (IDM): horário marcado na agenda em %s sem oportunidade." % str(e.get("start"))[:16],
                "expected_close_date": None, "tags_uuids": [], "sale_quote_form": orcamento_form(pid, FILA_PESSOA)})
            uuid = (o or {}).get("uuid")
            if uuid:
                chk = _don._req("GET", "crm/opportunity/" + uuid)
                if not chk.get("sale_quote_id"):
                    _don._req("POST", "sales-quotes", orcamento_form(pid, FILA_PESSOA, chk.get("id")))
                if f10:
                    db.collection("escuta_abertura").document(f10).set({"ok": True, "opp": uuid, "criada": True, "pessoa": pid,
                        "motivo": "agenda", "em": _now_utc().isoformat() + "Z"}, merge=True)
                ST_AG["abertas"] += 1
                feitos.add(pid)
                print("[abertura] agenda: aberta %s (%s)" % (e.get("title"), serv), flush=True)
            log.document(e["uuid"]).set({"paciente": e.get("title"), "servicos": nomes, "data": e.get("start"),
                                         "acao": "aberta" if uuid else "erro", "opp": uuid, "resp": None if uuid else str(o)[:200],
                                         "em": _now_utc().isoformat() + "Z"})
        ref.set({"uuids": sorted(vistos)[-5000:]}, merge=True)
        ST_AG.update({"ultima": _now_utc().isoformat() + "Z", "erro": None})
    except Exception as ex:
        ST_AG["erro"] = repr(ex)[:200]
        print("[abertura] agenda erro: %r" % ex, flush=True)

def iniciar_agenda(sched):
    if sched is None or os.environ.get("ABERTURA_AGENDA_ON", "1") == "0":
        return
    sched.add_job(varredura_agenda, "interval", minutes=3)
    print("[abertura] agenda ligada (3 min)", flush=True)
