# -*- coding: utf-8 -*-
# IDM - Motor de Cruzamento (Bloco B). Conversa (CliniChat) e a fonte de verdade.
# So-leitura. PII (nome/telefone) vai SO pro Firestore trancado, nunca pro repo publico.
import os, re, json, time, unicodedata, datetime as dt
import urllib.request, urllib.error, urllib.parse
import motor_fila as mf
import firebase_writer as fw

CLINI = "https://clinichat.clinicaexperts.com.br"

def _norm_nome(s):
    s = (s or "").strip().lower()
    s = unicodedata.normalize("NFKD", s)
    out = []
    for c in s:
        if unicodedata.combining(c):
            continue
        out.append(c if (c.isalpha() or c == " ") else " ")
    return " ".join("".join(out).split())

def _cc(path):
    tok = fw.get_token()
    if not tok:
        return None, "sem_cracha"
    req = urllib.request.Request(CLINI + path, headers={
        "Authorization": "Bearer " + tok,
        "User-Agent": mf.UA,
        "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            return json.loads(r.read().decode("utf-8", "ignore")), None
    except urllib.error.HTTPError as e:
        return None, "http_%s" % e.code
    except Exception as e:
        return None, str(e)[:60]

def _fone(p):
    d = re.sub(r"\D", "", p or "")
    if len(d) >= 12 and d.startswith("55"):
        d = d[2:]
    if len(d) >= 10:
        d = d[:2] + d[-8:]
    return d

_COMPRADORES = set()
try:
    with open("compradores.txt") as _fh:
        _COMPRADORES = set(x.strip() for x in _fh if x.strip())
except Exception:
    pass

def _eh_comprador(fone):
    if not fone or not _COMPRADORES:
        return False
    salt = os.environ.get("FONE_SALT")
    if not salt:
        return False
    import hmac, hashlib
    h = hmac.new(salt.encode(), fone.encode(), hashlib.sha256).hexdigest()
    return h in _COMPRADORES

def _lista(status=None, cap=800):
    filtro = {} if status is None else {"status": status}
    out, frm, step = [], 0, 50
    while frm < cap:
        f = urllib.parse.quote(json.dumps(filtro))
        data, err = _cc("/contact-channel?from=%d&to=%d&orderBy=lastMessageTime%%3ADESC&filters=%s" % (frm, frm + step, f))
        if err or not data:
            break
        ccs = data.get("contactChannels") or []
        out += ccs
        total = ((data.get("pagination") or {}).get("total")) or 0
        frm += step
        if frm >= total or not ccs:
            break
        time.sleep(0.2)
    return out

_RUIDO = re.compile(r"confirme o seu hor|j. est. reservad|uhuull|para confirmar o agendamento|seu agendamento foi|lembrete de agendamento|avalia..o de atendimento|pesquisa de satisfa", re.I)
_FORN = re.compile(r"represent|fornecedor|parceria|cat.logo|tabela de pre|revenda|distribuidor|tem mais clientes|divulga|antecipa..o de recebi", re.I)

_MSG_CACHE = {}
_FONTE_ULTIMA = None

def _lt_conv(c):
    # Ultima atividade REAL = data da ultima MENSAGEM (29/10/2026).
    # lastMessageTime vem None da API; conversation.updatedAt muda por evento de ticket (abrir/fechar)
    # e fazia lead parado parecer ativo. Fallbacks so se a ultima mensagem nao vier.
    cv = c.get("conversation") or {}
    lm = cv.get("lastMessage") if isinstance(cv.get("lastMessage"), dict) else {}
    return (lm.get("createdAt") or cv.get("lastActivityTime") or c.get("lastMessageTime")
            or cv.get("updatedAt") or c.get("updatedAt") or "")

def _de_conv(c):
    # 30/10: quem mandou a ULTIMA mensagem (lead | equipe | None). Bot/automacao nao conta como resposta da equipe.
    cv = c.get("conversation") or {}
    lm = cv.get("lastMessage") if isinstance(cv.get("lastMessage"), dict) else {}
    st = str(lm.get("senderType") or "").lower()
    if st.startswith("contact"):
        return "lead"
    if st == "users":
        return "equipe"
    return None


_AGENDA = {"fones": {}, "t": 0.0, "erro": None, "n": 0}

def agenda_cached(ttl=600):
    """fone -> proximo agendamento FUTURO (API oficial /bookings, de agora ate +120 dias). Cache 10 min."""
    now = time.time()
    if _AGENDA["t"] and now - _AGENDA["t"] < ttl:
        return _AGENDA["fones"]
    try:
        sp = dt.datetime.utcnow() - dt.timedelta(hours=3)
        ini = sp.strftime("%Y-%m-%dT%H:%M:00-03:00")
        fim = (sp + dt.timedelta(days=60)).strftime("%Y-%m-%dT23:59:59-03:00")
        # paginacao propria: o api_all para na 1a pagina quando o meta nao traz last_page (so 'of')
        bs, pg, meta = [], 1, {}
        while pg <= 80:
            d = mf.api("bookings?starts_at=%s&ends_at=%s&per_page=100&page=%d" % (ini, fim, pg)) or {}
            data = d.get("data") or []
            meta = d.get("meta") or {}
            bs += data
            tot = meta.get("of") or meta.get("total") or 0
            last = meta.get("last_page")
            if not data or (tot and len(bs) >= tot) or (last and pg >= last):
                break
            pg += 1
        _AGENDA["meta"] = {k: meta.get(k) for k in list(meta)[:8]}
        _AGENDA["paginas"] = pg
        out = {}
        for b in bs or []:
            st = str(b.get("status") or "").lower()
            if any(k in st for k in ("cancel", "delet", "noshow", "no_show", "falt", "desmarc")):
                continue
            p = b.get("patient") or {}
            f = _fone(p.get("phone"))
            if not f:
                continue
            w = str(b.get("starts_at") or "")
            if f not in out or w < out[f]["quando"]:
                procs = ", ".join(str(x.get("name") or "") for x in (b.get("procedures") or []) if isinstance(x, dict))
                out[f] = {"quando": w, "servico": procs[:70]}
        _AGENDA.update({"fones": out, "t": now, "erro": None, "n": len(bs or [])})
    except Exception as e:
        _AGENDA["erro"] = repr(e)[:160]
        _AGENDA["t"] = now - ttl + 120   # tenta de novo em 2 min, mantem o ultimo bom
    return _AGENDA["fones"]

_IDX_TRY = {"t": 0.0}

def proximo_passo(fone_raw):
    """Regra do gestor (30/10): lead em andamento esta EM DIA se tem proximo passo com data:
    agendamento futuro OU tarefa aberta no CRM vencendo hoje ou depois. Nota/descricao nao entram aqui."""
    f = _fone(fone_raw)
    if not _OPP_POR_FONE and time.time() - _IDX_TRY["t"] > 600:
        _IDX_TRY["t"] = time.time()
        try:
            indice_ce_cached()
        except Exception:
            pass
    hoje = (dt.datetime.utcnow() - dt.timedelta(hours=3)).date().isoformat()
    ag = agenda_cached().get(f) if f else None
    opps = list(_OPP_POR_FONE.get(f, [])) if f else []
    vivas = [o for o in opps if opp_viva(o.get("pipeline"), o.get("stage"))]
    etapa = vivas[0].get("stage") if vivas else None
    tarefas = [t for o in vivas for t in (o.get("tarefas") or [])]
    futuras = sorted(t["vence"] for t in tarefas if t.get("vence") and t["vence"][:10] >= hoje)
    vencidas = sorted(t["vence"] for t in tarefas if t.get("vence") and t["vence"][:10] < hoje)
    base = {"etapa": etapa, "tem_opp_viva": bool(vivas), "tem_opp": bool(opps)}
    if ag:
        return dict(base, ok=True, tipo="agendamento", quando=ag["quando"], servico=ag.get("servico"),
                    atualizar_etapa=bool(vivas) and not (etapa or "").lower().startswith("agend"))
    if futuras:
        return dict(base, ok=True, tipo="tarefa", quando=futuras[0])
    if vivas and (etapa or "").lower().startswith("agend"):
        # etapa diz Agendamento, mas nao ha horario na agenda (60 dias): dado errado no CRM
        return dict(base, ok=False, tipo="agendamento_sem_agenda", quando=(vencidas[-1] if vencidas else None))
    if vencidas:
        return dict(base, ok=False, tipo="vencida", quando=vencidas[-1])
    return dict(base, ok=False, tipo=("sem_data" if tarefas else "nenhum"), quando=None)


_CONFIRMA = re.compile(
    r"^[\s\W]*((ok+|okay|obrigad[ao]s?|muito obrigad[ao]|obg|brigad[ao]|blz|beleza|t[aá]( bom)?|certo|perfeito|combinado|"
    r"combinad[ií]ssimo|show|tudo bem|de nada|igualmente|am[eé]m|boa noite|bom dia|boa tarde|valeu|vlw|tchau|"
    r"at[eé] (mais|logo|amanh[aã]|l[aá]|segunda|ter[cç]a|quarta|quinta|sexta|s[aá]bado)|confirmad[oa]s?|confirmo|"
    r"fechado|entendi|anotado|estarei a[ií]|estarei l[aá]|pode deixar|maravilha|[oó]timo|agrade[cç]o|"
    r"[\U0001F44D\U0001F64F\u2764\uFE0F\U0001F60A\U0001F970\U0001F618\U0001F44F\U0001F917\U0001F49A\U0001F49C\U0001F499\U0001F60D\U0001F642\U0001F604]+)"
    r"[\s!.,;\W]*)+$", re.I)
_ULT_CACHE = {}

def _eh_confirmacao(txt, tipo=None):
    """01/12: figurinha, reacao ou mensagem so de emoji tambem encerram (nao pedem resposta)."""
    if str(tipo or "").lower() in ("sticker", "reaction"):
        return True
    if not txt:
        return False
    if not re.search(r"[0-9A-Za-zÀ-ÿ]", txt) and len(txt) <= 40:
        return True
    return len(txt) <= 120 and "?" not in txt and bool(_CONFIRMA.match(txt))

def ultima_do_lead(conv_id, lt):
    """Quando a ultima mensagem e do lead: ela pede resposta? Nao pede se for so confirmacao/agradecimento
    ou se a equipe reagiu com emoji a ela. Cache por (conversa, data da ultima msg)."""
    k = (str(conv_id), lt or "")
    if k in _ULT_CACHE:
        return _ULT_CACHE[k]
    try:                                    # 30/10 passo 4: banco primeiro
        import fonte as _fonte
        _m = _fonte.ultima(conv_id, lt)
        if _m:
            txt = (_m.get("texto") or "").strip()
            reac = _m.get("reacoes") or []
            out = {"de": _m.get("de"), "reagida": any(r != "lead" for r in reac),
                   "confirmacao": _eh_confirmacao(txt, _m.get("tipo")),
                   "tipo": _m.get("tipo"), "n_reacoes": len(reac), "fonte": "banco"}
            _ULT_CACHE[k] = out
            return out
    except Exception:
        pass
    data, err = _cc("/conversation/messages/%s?from=0&to=8&orderBy=createdAt%%3ADESC&filters=%%7B%%7D" % conv_id)
    if err or not data:
        return None
    its = [m for m in (data.get("conversationItems") or []) if m.get("senderType") in ("contacts", "users")]
    its.sort(key=lambda m: str(m.get("date") or m.get("createdAt") or ""), reverse=True)
    if not its:
        return None
    m = its[0]
    txt = str(m.get("content") or "").strip()
    reacoes = m.get("reactions") or []
    reagida = any(isinstance(r, dict) and str(r.get("senderType") or r.get("sender_type") or "users").lower() != "contacts"
                  for r in reacoes) or (bool(reacoes) and not any(isinstance(r, dict) for r in reacoes))
    out = {"de": "lead" if m.get("senderType") == "contacts" else "equipe", "reagida": bool(reagida),
           "confirmacao": _eh_confirmacao(txt, m.get("type")),
           "tipo": m.get("type"), "n_reacoes": len(reacoes)}
    if len(_ULT_CACHE) > 3000:
        _ULT_CACHE.clear()
    _ULT_CACHE[k] = out
    return out


def _primeira_msg(conv_id):
    if conv_id in _MSG_CACHE:
        return _MSG_CACHE[conv_id]
    try:                                    # 30/10 passo 4: banco primeiro
        import fonte as _fonte
        _t = _fonte.primeira_do_lead(conv_id)
        if _t:
            _MSG_CACHE[conv_id] = _t
            return _t
    except Exception:
        pass
    data, err = _cc("/conversation/messages/%s?from=0&to=25&orderBy=createdAt%%3AASC&filters=%%7B%%7D" % conv_id)
    if err or not data:
        time.sleep(0.3)
        return None
    items = [m for m in (data.get("conversationItems") or []) if m.get("senderType") == "contacts"]
    items.sort(key=lambda m: m.get("date") or "")
    msg = ""
    for m in items:
        t = (m.get("content") or m.get("audioTextContent") or "").strip()
        if t:
            msg = t
            break
    _MSG_CACHE[conv_id] = msg
    time.sleep(0.4)
    return msg

def _classifica_origem(msg, ct):
    t = " " + (msg or "").lower() + " "
    def has(*ks):
        return any(k in t for k in ks)
    if has("vi o anuncio", "vi o an\u00fancio", "vim pelo anuncio", "vim pelo an\u00fancio",
           "do anuncio", "do an\u00fancio", "pelo anuncio", "pelo an\u00fancio",
           "anuncio de pos", "an\u00fancio de p\u00f3s",
           "quais sao os procedimentos de pos", "quais s\u00e3o os procedimentos de p\u00f3s",
           "quero saber mais sobre o tratamento para flacidez"):   # 26/11: CAM 11 Flacidez = trafego (captacao)
        return "trafego_pago"
    try:                                   # 28/11: frases pre-preenchidas lidas no Meta (monitor) tambem sao trafego
        import meta_monitor as _mm
        if _mm.eh_frase_de_anuncio(msg):
            return "trafego_pago"
    except Exception:
        pass
    if has("da bio", "pagina bio", "p\u00e1gina bio", "link da bio", "vim da bio", "sua pagina bio", "sua p\u00e1gina bio"):
        return "organico_bio"
    if has("indica", "indicou", "indicaram", "fui indicad", "me indic"):
        return "relacionamento_indicacao"
    if has("pelo site", "no site", "pelo seu site", "do site"):
        return "organico_site"
    if has("no google", "pelo google", "pesquisei no google", "achei no google"):
        return "organico_google"
    if has("instagram", "direct", " insta "):
        return "organico_instagram"
    if ct.get("instagramIgId") or ct.get("instagramUsername"):
        return "organico_instagram"
    return "nao_informada"

_PAT_CACHE = {}

def _patient_fones(uuid):
    if uuid in _PAT_CACHE:
        return _PAT_CACHE[uuid]
    raw = mf.api("patients/" + uuid)
    pd = raw.get("data") or raw
    fones = set()
    if isinstance(pd, dict):
        ph = pd.get("phone")
        if isinstance(ph, dict):
            ph = ph.get("number") or ph.get("phone")
        f = _fone(ph)
        if f:
            fones.add(f)
        for c in (pd.get("contacts") or []):
            v = None
            if isinstance(c, dict):
                v = c.get("phone") or c.get("number") or c.get("value") or c.get("content")
                if isinstance(v, dict):
                    v = v.get("number")
            elif isinstance(c, str):
                v = c
            f = _fone(v)
            if f:
                fones.add(f)
    _PAT_CACHE[uuid] = fones
    time.sleep(0.22)
    return fones

def _fones_do_registro(p):
    fs = set()
    ph = p.get("phone")
    if isinstance(ph, dict):
        ph = ph.get("number") or ph.get("phone")
    f = _fone(ph)
    if f:
        fs.add(f)
    for c in (p.get("contacts") or []):
        v = None
        if isinstance(c, dict):
            v = c.get("phone") or c.get("number") or c.get("value") or c.get("content")
            if isinstance(v, dict):
                v = v.get("number")
        elif isinstance(c, str):
            v = c
        f = _fone(v)
        if f:
            fs.add(f)
    return fs

_OPP_POR_FONE = {}
_FONE2UUID = {}     # telefone normalizado -> set de uuids de paciente
_UUID_OPPS = {}     # uuid -> lista de oportunidades
_UUID_COMPROU = set()  # uuids que ja compraram (Ganho/CLIENTES)
_OPP_NOMES = {}     # nome normalizado -> comprou (fallback quando nao achar por telefone)
_COMPROU_FONE = set()  # telefones que ja compraram (Ganho/CLIENTES), via API interna (criterio antigo: so reserva)
_GANHO_FONE = set()    # 03/12: telefones com oportunidade em etapa Ganho agora (vale na hora)

def _comprou(f):
    """03/12 (Xandao): cliente = comprou de verdade pela regra unica, OU oportunidade em Ganho agora, OU comprador do Zandu.
    Funil CLIENTES sem compra nao faz ser cliente. Enquanto a regra nao calculou o contato, vale o criterio antigo."""
    if not f:
        return False
    if f in _GANHO_FONE or _eh_comprador(f):
        return True
    try:
        import origem_regra as _rg
        r = _rg.comprou(f)
    except Exception:
        r = None
    return r if r is not None else (f in _COMPROU_FONE)

INTERNAL = "https://api.clinicaexperts.com.br"

def _app_jwt():
    # app_jwt (Sanctum) para a API INTERNA de CRM. Preferencia: env CE_APP_JWT; senao o guardado no Firestore.
    t = os.environ.get("CE_APP_JWT")
    if t:
        return t.strip()
    try:
        return fw.get_app_jwt()
    except Exception:
        return None

def _api_interna_all(path, cap_pages=30):
    tok = _app_jwt()
    if not tok:
        return None, "sem_app_jwt"
    out, pg = [], 1
    sep = "&" if "?" in path else "?"
    while pg <= cap_pages:
        url = INTERNAL + "/" + path.lstrip("/") + "%spage=%d" % (sep, pg)
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + tok, "User-Agent": mf.UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            return (out or None), "http_%s" % e.code
        except Exception as e:
            return (out or None), str(e)[:60]
        data = d.get("data") or []
        out += data
        m = d.get("meta") or {}
        total = m.get("total") or m.get("of") or 0
        if not data or (total and len(out) >= total):
            break
        pg += 1
    return out, None

# 01/12: estado REAL da leitura do CRM. ao_vivo=False quando a API interna falhou e o painel esta usando o
# mapa salvo (foto antiga). O painel e o /gate mostram isso; nunca mais "Ao vivo" com dado congelado.
CRM_VIVO = {"ao_vivo": None, "erro": None, "checado_em": None, "ultimo_ok": None, "congelado_desde": None}

def _indice_ce():
    # Oportunidades pela API INTERNA do CRM: traz customer.phone de TODO contato (lead incluso).
    # A API oficial so devolve patient{uuid,name} SEM telefone, e lead nao vive em /patients -> por isso falhava.
    _OPP_POR_FONE.clear(); _FONE2UUID.clear(); _UUID_OPPS.clear(); _UUID_COMPROU.clear(); _OPP_NOMES.clear()
    _COMPROU_FONE.clear(); _GANHO_FONE.clear()
    opps, err = _api_interna_all("api/crm/opportunity?per_page=100")
    opps = opps or []
    match = 0
    for o in opps:
        cust = o.get("customer") or {}
        ph = cust.get("phone")
        if isinstance(ph, dict):
            ph = ph.get("number") or ph.get("phone")
        f = _fone(ph)
        pipe = o.get("pipeline_name") or (o.get("pipeline") or {}).get("name") or ""
        st = o.get("stage")
        stage = (st.get("name") if isinstance(st, dict) else st) or ""
        comprou = pipe.upper().startswith("CLIENTES") or stage.lower().startswith("ganho")
        od = {"amount": o.get("amount"), "stage": stage, "status": o.get("status"), "pipeline": pipe,
              # 30/10: has_task do CE vem True para TODAS (enganoso). Verdade = tarefa NAO concluida na lista 'tasks'.
              "has_task": any(isinstance(_t, dict) and not (_t.get("done") or _t.get("status") == "completed") for _t in (o.get("tasks") or [])),
              # 30/10 regra nova: proximo passo = tarefa ABERTA com data (vence hoje ou depois) ou agendamento futuro
              "tarefas": [{"vence": str(_t.get("ends_at") or _t.get("due_date") or _t.get("starts_at") or "")[:19],
                           "resumo": str(_t.get("summary") or _t.get("title") or "")[:60]}
                          for _t in (o.get("tasks") or [])
                          if isinstance(_t, dict) and not (_t.get("done") or _t.get("status") == "completed")][:6]}
        if f:
            _OPP_POR_FONE.setdefault(f, []).append(od)
            if comprou:
                _COMPROU_FONE.add(f)
            if stage.lower().startswith("ganho"):
                _GANHO_FONE.add(f)
            match += 1
        else:
            nm = _norm_nome(cust.get("name"))
            if len(nm) >= 5 and " " in nm:
                _OPP_NOMES[nm] = _OPP_NOMES.get(nm, False) or comprou
    # Resiliencia: se a API interna falhou/veio vazia (app_jwt expirou), usa o ULTIMO mapa salvo;
    # se veio cheia, PERSISTE o mapa (sobrevive a restart e a expiracao do token; o webhook o mantem vivo).
    usou_mapa = False
    salvo_em = None
    if err and _OPP_POR_FONE:
        # 01/12: leitura PARCIAL (caiu no meio da paginacao) nao vale: descarta e usa o mapa salvo inteiro
        _OPP_POR_FONE.clear(); _COMPROU_FONE.clear()
    if not _OPP_POR_FONE:
        try:
            mp = fw.get_crm_map()
            if mp:
                for _f, _lst in (mp.get("fones") or {}).items():
                    _OPP_POR_FONE[_f] = _lst
                for _f in (mp.get("comprou") or []):
                    _COMPROU_FONE.add(_f)
                usou_mapa = True
                salvo_em = mp.get("_salvo_em")
        except Exception as _em:
            print("[indice] erro ao carregar mapa salvo:", _em)
    else:
        try:
            fw.save_crm_map({"fones": _OPP_POR_FONE, "comprou": list(_COMPROU_FONE)})
        except Exception:
            pass
    _agora = int(time.time())
    if usou_mapa or err:
        CRM_VIVO.update({"ao_vivo": False, "erro": err or "vazio", "checado_em": _agora,
                         "congelado_desde": salvo_em or CRM_VIVO.get("ultimo_ok")})
    else:
        CRM_VIVO.update({"ao_vivo": True, "erro": None, "checado_em": _agora, "ultimo_ok": _agora,
                         "congelado_desde": None})
    diag = {"fonte": ("mapa_salvo" if usou_mapa else "api_interna"), "opps": len(opps), "opp_com_fone": match,
            "fones_distintos": len(_OPP_POR_FONE), "compraram_fones": len(_COMPROU_FONE),
            "opp_nomes_n": len(_OPP_NOMES), "erro_interna": err, "usou_mapa_salvo": usou_mapa}
    return set(_OPP_POR_FONE.keys()), set(_COMPROU_FONE), _OPP_NOMES, len(opps), diag


def _opps_do_fone(fone_raw):
    # telefone -> oportunidades (index da API interna: tem customer.phone de lead e cliente).
    f = _fone(fone_raw)
    return list(_OPP_POR_FONE.get(f, [])), f


_IDX_CACHE = {"t": 0.0, "data": None}

def indice_ce_cached(ttl=1800):
    # Reusa o indice ja construido pelo cruzamento (compartilhado via _IDX_CACHE); so reconstroi se velho.
    now = time.time()
    if _IDX_CACHE["data"] and (now - _IDX_CACHE["t"]) < ttl:
        return _IDX_CACHE["data"]
    opp_fones, comprou_fones, opp_nomes, _n, _d = _indice_ce()
    _IDX_CACHE["data"] = (opp_fones, comprou_fones, opp_nomes)
    _IDX_CACHE["t"] = now
    return _IDX_CACHE["data"]

def classifica_identidade(fone_raw, nome=None, idx=None):
    # Sinal de APOIO: cliente | lead_cadastrado | novo. Cruza por telefone -> oportunidade (API interna).
    f = _fone(fone_raw)
    if not f:
        return "novo"
    comprou = _comprou(f)
    tem_opp = bool(_OPP_POR_FONE.get(f))
    if not tem_opp:
        nm = _norm_nome(nome)
        if len(nm) >= 5 and " " in nm and nm in _OPP_NOMES:
            tem_opp = True
            comprou = comprou or _OPP_NOMES[nm]
    if comprou:
        return "cliente"
    if tem_opp:   # tem oportunidade/cadastro no CE = lead cadastrado
        return "lead_cadastrado"
    return "novo"



REATIV_ENGAJADA = ("respondeu", "avalia", "compareceu")

def opp_viva(pipe, stage):
    """26/11 (etapa 3): lead vivo = LEADS fora de Perdido/Desqualif./Ganho OU REATIVACAO ja engajada
    (Respondeu, Avaliacao agendada, Compareceu). 'A enviar'/D0/D3/D7 da reativacao fria nao entram."""
    pipe = (pipe or "").upper(); st = (stage or "").lower()
    if pipe.startswith("LEADS"):
        return not st.startswith(("perdido", "desqualific", "ganho"))
    if pipe.startswith("REATIV"):
        return st.startswith(REATIV_ENGAJADA)
    return False

def situacao_lead(fone_raw):
    # Olha SO o funil LEADS: 'ativo' = tem opp LEADS viva (nao Perdido/Desqualificado/Ganho);
    # 'perdido' = tem opp mas nenhuma LEADS viva (Perdido/Desqualif. ou so Reativacao/Cliente -> Reativacao);
    # 'sem_opp' = nenhuma oportunidade (furo do comercial).
    opps, _f = _opps_do_fone(fone_raw)
    if not opps:
        return "sem_opp"
    for o in opps:
        pipe = (o.get("pipeline") or "").upper()
        s = (o.get("stage") or "").lower()
        if opp_viva(pipe, s):
            return "ativo"
    return "perdido"


def contexto_ce(fone_raw, nome=None):
    _raw, f = _opps_do_fone(fone_raw)
    _seen, _uniq = set(), []
    for _o in _raw:
        _k = (_o.get("amount"), _o.get("stage"), _o.get("status"))
        if _k in _seen:
            continue
        _seen.add(_k); _uniq.append(_o)
    def _ativa(_op):
        _s = (_op.get("stage") or "").lower()
        return not _s.startswith(("perdido", "desqualific", "ganho"))
    # 30/10 regra nova: "sem proximo passo" = opp LEADS viva sem tarefa com data futura e sem agendamento futuro
    try:
        _pp = proximo_passo(fone_raw)
        sem_tarefa = bool(_pp.get("tem_opp_viva")) and not _pp.get("ok")
    except Exception:
        _pp = {}
        sem_tarefa = any((_ativa(_op) and _op.get("has_task") is False) for _op in _uniq)
    out = {"oportunidades": [{k: v for k, v in _o.items() if k != "tarefas"} for _o in _uniq[:5]], "tags": "", "annotation": "",
           "sem_tarefa": sem_tarefa, "proximo_passo": _pp}
    if f:
        try:
            d = mf.api("patients?phone=" + f)
            arr = (d.get("data") or []) if isinstance(d, dict) else []
            if arr:
                p0 = arr[0]
                tg = p0.get("tags") or []
                out["tags"] = ", ".join((t.get("name", "") if isinstance(t, dict) else str(t)) for t in tg)
                out["annotation"] = (p0.get("annotation") or "")[:240]
        except Exception as e:
            out["erro"] = str(e)[:80]
    return out


PROG = {"etapa": "boot", "em": 0}

def _prog(msg):
    PROG["etapa"] = msg; PROG["em"] = int(time.time())
    print("[cruzamento] " + msg, flush=True)

def verificar_gate():
    # Gate de SAUDE (sem PII): o cruzamento so vale se a API interna respondeu com volume plausivel.
    # Se o app_jwt falhar/expirar, _OPP_POR_FONE vem vazio -> gate falha -> NAO publica (mantem dado antigo).
    fones = len(_OPP_POR_FONE)
    opps_total = sum(len(v) for v in _OPP_POR_FONE.values())
    min_fones = int(os.environ.get("GATE_MIN_FONES", "120"))
    passou = (fones >= min_fones) and (len(_COMPROU_FONE) > 0) and (opps_total >= min_fones)
    return {"passou": passou, "fones_com_opp": fones, "opps_total": opps_total,
            "compraram": len(_COMPROU_FONE), "min_exigido": min_fones,
            "crm_ao_vivo": CRM_VIVO.get("ao_vivo"), "crm_congelado_desde": CRM_VIVO.get("congelado_desde")}


def rodar_cruzamento(max_msg=130):
    t0 = time.time()
    _prog("START")
    opp_fones, comprou_fones, opp_nomes, n_opps, idx_diag = _indice_ce()
    global _FONTE_ULTIMA
    _FONTE_ULTIMA = "clinichat"
    _prog('indice ok opps=%d' % n_opps)
    _GATE = verificar_gate()
    if not _GATE["passou"]:
        _prog('GATE FALHOU fones=%d min=%d — NAO publica' % (_GATE["fones_com_opp"], _GATE["min_exigido"]))
        return {"gerado_em": dt.datetime.now().isoformat(timespec="seconds"),
                "gate_falhou": True, "gate": _GATE, "diag_idx": idx_diag, "opps_crm": n_opps}
    _IDX_CACHE["data"] = (opp_fones, comprou_fones, opp_nomes); _IDX_CACHE["t"] = time.time()
    desde = os.environ.get("ESCUTA_DESDE") or (dt.date.today() - dt.timedelta(days=int(os.environ.get("ESCUTA_DIAS", "90")))).isoformat()
    convs = None
    try:                                    # 30/10 passo 4: lista do indice gravado pelo coletor
        import fonte as _fonte
        convs = _fonte.indice()
        if convs:
            _FONTE_ULTIMA = "banco"
    except Exception:
        convs = None
    if not convs:
        convs = _lista(None)
    _prog('lista %d convs (fonte=%s)' % (len(convs), _FONTE_ULTIMA))
    seen, fila, total = set(), [], 0
    for c in convs:
        cid = c.get("conversationId")
        if cid and cid in seen:
            continue
        if cid:
            seen.add(cid)
        total += 1
        dcri = (c.get("createdAt") or (c.get("conversation") or {}).get("createdAt") or "")[:10]
        if dcri and dcri >= desde:
            fila.append(c)
    buckets = {"lead_sem_oport_frio": 0, "lead_sem_oport_crosssell": 0, "lead_andamento": 0,
               "cliente_operacional": 0, "ruido": 0, "revisar": 0, "sem_telefone": 0, "pendente_leitura": 0}
    origem_tot = {}
    novas_leituras = 0
    cand, itens, universo = [], [], []
    _prog('fila=%d match' % len(fila))
    for c in fila:
        ct = c.get("contact") or {}
        f = _fone(ct.get("phone") or c.get("identifier"))
        if not f:
            buckets["sem_telefone"] += 1
            continue
        tem_opp = bool(_OPP_POR_FONE.get(f))
        comprou = _comprou(f)
        if not tem_opp:
            nm = _norm_nome(ct.get("name"))
            if len(nm) >= 5 and " " in nm and nm in _OPP_NOMES:
                tem_opp = True
                comprou = comprou or _OPP_NOMES[nm]
        if tem_opp:
            buckets["cliente_operacional" if comprou else "lead_andamento"] += 1
            universo.append({"conv": c.get("conversationId"), "nome": ct.get("name"),
                             "telefone": ct.get("phone") or c.get("identifier"),
                             "lt": _lt_conv(c), "de": _de_conv(c),
                             "criado": (c.get("createdAt") or (c.get("conversation") or {}).get("createdAt") or "")[:10],
                             "identidade": "cliente" if comprou else "lead_cadastrado",
                             "situacao": situacao_lead(f)})
            continue
        cand.append((c, f, comprou))
    _prog('match ok cand=%d lendo 1a-msg' % len(cand))
    for c, f, comprou in cand:
        cid = c.get("conversationId")
        ct = c.get("contact") or {}
        if novas_leituras and novas_leituras % 25 == 0:
            _prog('lidas %d 1a-msgs' % novas_leituras)
        ja = cid in _MSG_CACHE
        if not ja and novas_leituras >= max_msg:
            buckets["pendente_leitura"] += 1
            continue
        if not ja:
            novas_leituras += 1
        msg = _primeira_msg(cid) or ""
        low = msg.lower()
        if not low.strip():
            buckets["pendente_leitura"] += 1
            continue
        if _RUIDO.search(low):
            buckets["ruido"] += 1
            continue
        if _FORN.search(low):
            buckets["revisar"] += 1
            bucket = "revisar"
        else:
            bucket = "lead_sem_oport_crosssell" if comprou else "lead_sem_oport_frio"
            buckets[bucket] += 1
            universo.append({"conv": cid, "nome": ct.get("name"),
                             "telefone": ct.get("phone") or c.get("identifier"),
                             "lt": _lt_conv(c), "de": _de_conv(c),
                             "criado": (c.get("createdAt") or (c.get("conversation") or {}).get("createdAt") or "")[:10],
                             "identidade": classifica_identidade(f, ct.get("name")),
                             "situacao": "sem_opp"})
        origem = _classifica_origem(msg, ct)
        origem_tot[origem] = origem_tot.get(origem, 0) + 1
        itens.append({
            "conversationId": cid,
            "nome": ct.get("name"),
            "telefone": ct.get("phone") or c.get("identifier"),
            "tag": ", ".join([t.get("name", "") if isinstance(t, dict) else str(t) for t in (ct.get("tags") or [])]) or "-",
            "bucket": bucket,
            "origem": origem,
            "primeira_msg": msg[:280],
            "comprou": comprou,
        })
    resumo = {
        "gerado_em": dt.datetime.now().isoformat(timespec="seconds"),
        "duracao_s": round(time.time() - t0, 1),
        "opps_crm": n_opps,
        "opp_fones_n": len(opp_fones),
        "comprou_fones_n": len(comprou_fones),
        "desde": desde,
        "fila_total": total,
        "compradores_zandu": len(_COMPRADORES),
        "fila_viva": len(fila),
        "fila_com_fone": len(fila) - buckets["sem_telefone"],
        "match_opp": buckets["cliente_operacional"] + buckets["lead_andamento"],
        "candidatos_sem_opp": len(cand),
        "novas_leituras": novas_leituras,
        "cache_msgs": len(_MSG_CACHE),
        "origem": origem_tot,
        "buckets": buckets,
        "diag_idx": idx_diag,
        "universo": universo,
    }
    _prog('fim universo=%d' % len(universo))
    try:
        _dbu = fw._get_db()
        if _dbu:
            _dbu.collection(os.environ.get("ESCUTA_ORFAOS_COLL", "escuta_orfaos")).document("universo").set(
                {"universo": universo[:600], "origem": origem_tot, "gerado_em": resumo["gerado_em"]})
    except Exception as _eu:
        print("[cruzamento] universo firestore erro:", _eu, flush=True)
    _grava(resumo, itens)
    return resumo

def _grava(resumo, itens):
    db = fw._get_db()
    if db is None:
        return
    try:
        # colecao interna do cruzamento (nome legado "escuta_orfaos" mantido p/ nao migrar dado vivo)
        coll = os.environ.get("ESCUTA_ORFAOS_COLL", "escuta_orfaos")
        payload = dict(resumo)
        payload["itens"] = itens[:200]
        payload.pop("universo", None)
        db.collection(coll).document("_snapshot").set(payload)
        print("[cruzamento] gravado: %s" % resumo["buckets"])
    except Exception as e:
        print("[cruzamento] erro ao gravar:", e)

if __name__ == "__main__":
    print(rodar_cruzamento())
