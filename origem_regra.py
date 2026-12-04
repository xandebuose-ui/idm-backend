# -*- coding: utf-8 -*-
"""
IDM - REGRA UNICA DE ORIGEM (03/12/2026, pedido do Xandao: "uma regra so, boa e segura, que da para conferir,
e dela todas as frentes sao alimentadas"). SPEC: 17-IDM-Escuta/SPEC-Regra-Unica-Origem.md

A origem e POR CHEGADA (cada oportunidade), nao por pessoa: quem nao comprou, foi dado como perdido e volta por
outro canal e lead de novo, com a origem nova; a venda conta para a origem dessa chegada.
CLIENTE = tem compra ANTES desta chegada: venda ganha ou atendimento pago (valor > 0), ou veio do sistema antigo
(Zandu/CRM/Lipari: todos compraram, Xandao 03/12). Ser "paciente" no CE NAO e ser cliente (o CE vira paciente ao
agendar); agendamento, atendimento, cortesia (comanda R$ 0) e orcamento nao contam.

decide()    -> a origem de UMA chegada, com a prova. Unica funcao que decide origem no IDM.
atualizar() -> calcula todas as chegadas de quem mudou e grava em escuta_origem_lead/{fone}.
Quem consome (sem regra propria, so com ORIGEM_REGRA=1): painel_mkt, origem_auto (CE), etiquetas e abertura.

Ordem (decisoes do Xandao em 03/12):
 0. correcao da gestao no painel (mkt_origem_override)
 1. fora da conta (interno, fornecedor, spam, teste)
 2. frase do anuncio de reativacao na 1a mensagem -> Trafego Pago (grupo reativacao)
 3. frase do anuncio na 1a mensagem -> Trafego Pago (se ja era cliente: grupo reativacao)
 4. ja era cliente antes desta chegada -> Base de clientes (com TimTim: Trafego Pago, grupo reativacao)
 5. indicacao dita na conversa -> Indicacao (ganha do canal da 1a mensagem, nao da frase do anuncio)
 6. canal da 1a mensagem (Bio, Site, Google, Instagram)            [1a mensagem ganha do TimTim]
 7. TimTim (clique rastreado no anuncio; CAM 09 = reativacao)      [so na 1a chegada: a ficha e da 1a]
 8. resposta a pergunta "como conheceu"
 9. origem declarada pela IA                                       [so na 1a chegada]
10. frases do lead (inclui ChatGPT / "busca pelo chat"); duas origens diferentes -> revisar
11. sem origem
"""
import os, re, json, hashlib, unicodedata, datetime as dt

import firebase_writer as _fw
import motor_cruzamento as _cruz

ORIG = {"Base de clientes": 447905, "Tráfego Pago": 587936, "Instagram": 392728, "Google": 392726,
        "Indicação": 392727, "Página Bio": 447442, "Site": 447251, "IA (ChatGPT)": 591831,
        "Relacionamento Dayane": 446955, "Outro": 446856}
# origem oficial -> (grupo do painel, canal do painel)
GRUPO = {"Tráfego Pago": ("trafego", None), "Página Bio": ("mkt", "Bio"), "Site": ("mkt", "Site"),
         "Google": ("mkt", "Google"), "Instagram": ("mkt", "Direct/Instagram"), "IA (ChatGPT)": ("mkt", "IA (ChatGPT)"),
         "Indicação": ("rel", None), "Relacionamento Dayane": ("rel", None), "Base de clientes": ("base", None),
         "Outro": ("nao", None)}
COD = {"trafego_pago": "Tráfego Pago", "organico_bio": "Página Bio", "organico_site": "Site", "organico_google": "Google",
       "organico_instagram": "Instagram", "relacionamento_indicacao": "Indicação"}
DECL = {"instagram": "Instagram", "anuncio": "Tráfego Pago", "google": "Google", "site": "Site",
        "indicacao_paciente": "Indicação", "indicacao_cirurgiao": "Indicação", "indicacao_outro": "Indicação"}
FORA = ("fornecedor_parceiro", "teste_interno", "equipe_interna", "spam", "sem_telefone")
def _f10(raw):
    d = re.sub(r"[^0-9]", "", str(raw or ""))
    if len(d) >= 12 and d.startswith("55"):
        d = d[2:]
    return d[:2] + d[-8:] if len(d) in (10, 11) else d
# telefones da equipe (os mesmos da cadencia e do enriquecedor): nunca sao lead, mesmo que a IA diga "cliente"
EQUIPE = set(_f10(v.split(":", 1)[-1]) for v in (os.environ.get("ATENDENTES_FONES", "isadora:11948631848,julia:11988611885") + "," +
             os.environ.get("ENRIQ_INTERNOS", "1897172800")).split(",") if v.strip())
REAT = re.compile(r"quero entender se meu pos", re.I)
# indicacao DA CLINICA (nao "o medico me indicou drenagem" / "foi indicado 10 sessoes" / "indicacao do tratamento")
_OBJ = r"(voces|vcs|a clinica|o instituto|o espaco|a dayane|a day|a dra|a doutora|aqui|esse lugar|essa clinica)"
IND = re.compile(r"\b(fui|fomos) indicad[ao]s?\b(?! (para|pra|a fazer|fazer|drenag|sess))"
                 r"|\bme indic(ou|aram) " + _OBJ + r"\b|\bindic(ou|aram) " + _OBJ + r"\b"
                 r"|\b(vim|cheguei|estou aqui|to aqui|entrei em contato) (pela|por|atraves da|atraves de) indicacao\b"
                 r"|\bpor indicacao d[aeo] (minha |meu |uma |um )?[a-z]{3,}"
                 r"|\bindicacao d[ao] (minha|meu) (amig|medic|cirurgi|irma|prima|mae|tia|cunhad|colega|vizinh|esposa|marido|filh)"
                 r"|\bquem (me )?indicou (voces|vcs|a clinica|o instituto|a dayane|foi)\b")
_INDNAO = re.compile(r"por indicacao d[aeo] (medic|cirurgi|dr|doutor)\w* (para|pra|fazer|de fazer)|indicacao d[ao] (tratamento|procedimento|drenag)")
RX = [("Tráfego Pago", re.compile(r"\b(vi|vim pelo|do|pelo|no|num|esse|seu) (anuncio|propaganda)\b|\bfacebook\b")),
      ("Página Bio", re.compile(r"\b(link|pagina) da bio\b|\bvim da bio\b")),
      ("Google", re.compile(r"\b(no|pelo|pesquisei no|achei no|vi no) google\b")),
      ("Site", re.compile(r"\b(vim pelo|pelo seu|vi no seu|achei no seu|pelo) site\b")),
      ("IA (ChatGPT)", re.compile(r"\bchar?t ?gpt\b|\bgemini\b|inteligencia artificial|\bbusca (pelo|no) chat\b|\bpesquis\w* no chat\b"
                                 r"|\bperguntei (pro|para o|ao|no) chat\b")),
      ("Instagram", re.compile(r"\b(no|pelo|vi no|te vi no|seu|do) (instagram|insta)\b|\bsigo (voces|vcs|a dayane|o instituto|a day)\b"))]
PERG = re.compile(r"como (voce |vc )?(nos )?(conheceu|chegou|encontrou|ficou sabendo)|onde (nos )?(conheceu|encontrou|viu)|por onde (nos )?(conheceu|chegou)")
ZANDU = re.compile(r"zandu|lipari", re.I)   # "CliniCRM" = cadastro feito pelo proprio CE: nao e sistema antigo
FOLGA = dt.timedelta(days=3)     # o lead costuma escrever antes de a oportunidade ser aberta
VERSAO = "7"
VERSOES_ORIGEM = ("4", "5", "6", "7")   # versoes com a mesma decisao de origem (o CE so e alinhado com elas)
ST = {"ultima": None, "ok": None, "erro": None, "contatos": 0, "recalculados": 0, "por_origem": {}, "revisar": 0}

def usar():
    """ORIGEM_REGRA=1: painel, CE, etiquetas e abertura passam a usar a regra unica. 0 (padrao): so calcula e guarda."""
    return os.environ.get("ORIGEM_REGRA", "1") == "1"     # 04/12: ligada com OK do Xandao (0 desliga sem publicar)

def _norm(s):
    s = unicodedata.normalize("NFKD", str(s or "").lower())
    return "".join(c for c in s if not unicodedata.combining(c))

def _utc(s):
    """ISO (com Z/fuso ou sem) -> datetime UTC ingenuo, ou None."""
    if not s:
        return None
    try:
        x = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00").replace(" ", "T")[:32])
    except Exception:
        try:
            x = dt.datetime.fromisoformat(str(s)[:19].replace(" ", "T"))
        except Exception:
            return None
    if x.tzinfo:
        x = x.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return x

def _r(origem, prova, forca, grupo=None, revisar=False):
    g, c = GRUPO.get(origem, ("nao", None)) if origem else ("nao", None)
    return {"origem": origem, "origin_id": ORIG.get(origem), "grupo": grupo or g, "canal": c, "prova": str(prova or "")[:200],
            "forca": forca, "fora": None, "revisar": bool(revisar), "versao": VERSAO}

def _fora(motivo):
    return {"origem": None, "origin_id": None, "grupo": "fora", "canal": None, "prova": "", "forca": None,
            "fora": motivo, "revisar": False, "versao": VERSAO}

def msgs(db, f10):
    """[(data, de, texto)] de todas as conversas do contato, em ordem."""
    out = []
    for col in db.collection("escuta_conversas").document(f10).collections():
        for m in col.stream():
            d = m.to_dict() or {}
            out.append((str(d.get("data") or ""), d.get("de"),
                        (d.get("texto") or "") + ((" " + d["transcricao"]) if d.get("transcricao") else "")))
    out.sort(key=lambda m: m[0])
    return out

def _gestao(o):
    """Correcao manual do painel -> resultado, ou None."""
    if o.get("nao_lead"):
        return _fora("marcado 'não é lead' pela gestão")
    if o.get("origem") in ORIG:     # correcao ja com a origem oficial
        return _r(o["origem"], (o.get("prova") or "informada pela gestão") + " (correção manual)", "gestao")
    b, c = o.get("bucket"), o.get("canal")
    if not b:
        return None
    prova = (o.get("prova") or "informada pela gestão") + " (correção manual)"
    if b in ("trafego", "reativacao"):
        return _r("Tráfego Pago", prova, "gestao", grupo=b)
    if b == "rel":
        return _r("Relacionamento Dayane" if "relacionamento" in _norm(o.get("prova")) else "Indicação", prova, "gestao")
    if b == "mkt":
        canal = {"Bio": "Página Bio", "Site": "Site", "Google": "Google", "Direct/Instagram": "Instagram", "IA (ChatGPT)": "IA (ChatGPT)"}.get(c)
        return _r(canal, prova, "gestao") if canal else _r(None, prova, "gestao")
    return _r(None, prova, "gestao")

def decide(ficha, ms, ovr=None, cliente=None, tipo_manual=None, primeira=True):
    """Origem de UMA chegada.
    ficha = escuta_leads/{fone} (descreve a 1a chegada); ms = mensagens DESTA chegada (msgs() recortado);
    ovr = correcao da gestao que vale para esta chegada; cliente = texto da prova de compra ANTES desta chegada, ou None;
    primeira = esta e a 1a chegada do contato (so ai valem 1a mensagem/TimTim/IA da ficha)."""
    f = ficha or {}
    ia = f.get("ia") or {}
    g = _gestao(ovr or {})
    if g:
        return g
    tipo = tipo_manual or f.get("tipo_contato") or ia.get("tipo_contato")
    if f.get("interno") or tipo in FORA or (f.get("fone") and _f10(f.get("fone")) in EQUIPE):
        return _fora("fora da conta (%s)" % (tipo or "interno"))
    lead = [t for _, de, t in (ms or []) if de == "lead" and (t or "").strip()]
    if primeira:
        txt1 = f.get("primeira_msg_lead") or (lead[0] if lead else "")
        cod = f.get("origem_codigo")
        camp = str(f.get("campanha_tintim") or "")
        decl = ia.get("origem_declarada")
    else:
        txt1, cod, camp, decl = (lead[0] if lead else ""), None, "", None
    if not cod or cod == "nao_informada":
        cod = _cruz._classifica_origem(txt1, {}) if txt1 else "nao_informada"
    n1 = _norm(txt1)
    if cod == "relacionamento_indicacao" and (not IND.search(n1) or _INDNAO.search(n1)):
        cod = "nao_informada"     # o codigo antigo pega qualquer "indica" ("o medico me indicou drenagem"): so vale indicacao da clinica
    # 2-3) frase de anuncio na 1a mensagem
    if REAT.search(n1):
        return _r("Tráfego Pago", "anúncio de reativação (1ª mensagem)", "forte", grupo="reativacao")
    if cod == "trafego_pago":
        return _r("Tráfego Pago", "frase do anúncio na 1ª mensagem: %s" % txt1[:90], "forte",
                  grupo="reativacao" if cliente else None)
    # 4) ja era cliente antes desta chegada
    if cliente:
        if camp:
            return _r("Tráfego Pago", "cliente que voltou pelo anúncio (TimTim %s)" % camp[:60], "forte", grupo="reativacao")
        return _r("Base de clientes", "já era cliente: %s" % cliente, "forte")
    # 5) indicacao dita na conversa (ganha do canal da 1a mensagem)
    _ia = dict(RX)["IA (ChatGPT)"]     # "o ChatGPT me indicou voces" = IA, nao indicacao
    ind = next((t for t in lead if IND.search(_norm(t)) and not _INDNAO.search(_norm(t)) and not _ia.search(_norm(t))), None)
    if ind:
        return _r("Indicação", "disse na conversa: %s" % ind[:100], "forte")
    # 6) canal da 1a mensagem
    if cod in COD:
        return _r(COD[cod], "1ª mensagem: %s" % txt1[:90], "forte")
    # 7) TimTim
    if camp:
        if re.search(r"CAM\s*0?9\b", camp):
            return _r("Tráfego Pago", "anúncio de reativação rastreado (TimTim %s)" % camp[:60], "forte", grupo="reativacao")
        return _r("Tráfego Pago", "anúncio rastreado (TimTim %s)" % camp[:60], "forte")
    # 8) resposta a "como conheceu"
    for i, (_, de, t) in enumerate(ms or []):
        if de == "equipe" and PERG.search(_norm(t)):
            for _, de2, t2 in [m for m in ms[i + 1:] if m[1] == "lead"][:3]:
                n2 = _norm(t2)
                hit = ("Instagram" if "insta" in n2 else "Google" if "google" in n2 else "Site" if re.search(r"\bsite\b", n2)
                       else "Tráfego Pago" if re.search(r"anuncio|propaganda|facebook", n2)
                       else "IA (ChatGPT)" if re.search(r"char?t ?gpt|gemini|\bchat\b", n2)
                       else "Indicação" if re.search(r"indic|\bamig[ao]s?\b|minha medica|meu medico|meu cirurgiao", n2) else None)
                if hit:
                    return _r(hit, "respondeu como conheceu: %s" % t2[:100], "media")
    # 9) IA
    d = DECL.get(decl)
    if d:
        return _r(d, "leitura da conversa pela IA (%s)" % decl, "media")
    # 10) frases do lead no resto da conversa
    achou = {}
    for t in lead:
        nt = _norm(t)
        for nome, rx in RX:
            if rx.search(nt):
                achou.setdefault(nome, t)
    if len(achou) == 1:
        k = list(achou)[0]
        return _r(k, "lead escreveu: %s" % achou[k][:100], "fraca")
    if len(achou) > 1:
        return _r(None, "conversa aponta " + " x ".join(achou), "fraca", revisar=True)
    return _r(None, "", None)

# ---------------------------------------------------------------- compras (confere no CE)
def _meta(e):
    m = e.get("metadata")
    if isinstance(m, str):
        try:
            m = json.loads(m)
        except Exception:
            m = {}
    return m if isinstance(m, dict) else {}

def compras_ce(customer_id, paginas=6):
    """-> (origem_cadastro, [datas UTC das compras]) do CE. Compra = comanda de venda (orcamento ganho) ou
    pagamento recebido, com valor > 0. Agendamento, atendimento, cortesia (R$ 0) e orcamento NAO sao compra."""
    import donos as _don
    if not customer_id:
        return None, []
    try:
        p = _don._req("GET", "person/patient/%s" % customer_id) or {}
    except Exception:
        p = {}
    p = (p.get("data") or p) if isinstance(p, dict) else {}
    todos = []
    for pg in range(1, paginas + 1):
        try:
            t = _don._req("GET", "timeline/person/%s?page=%d&per_page=100" % (customer_id, pg)) or {}
        except Exception:
            break
        ev = (t.get("data") or []) if isinstance(t, dict) else []
        todos.extend(ev)
        if len(ev) < 100:
            break
    return str(p.get("origin") or ""), compras_de(todos)

def _valor(m):
    try:
        return float(m.get("final_amount") or 0)
    except Exception:
        return 0.0

def compras_de(eventos):
    """[datas UTC das compras] a partir da linha do tempo do CE. Compra = comanda de venda > 0, pagamento recebido > 0,
    ou atendimento avulso pago: comanda avulsa > 0 com pagamento recebido no mesmo dia (o CE as vezes grava o
    pagamento sem valor; "pagou = comprou", Xandao 03/12)."""
    pago_dia = set(str(e.get("created_at") or "")[:10] for e in eventos if e.get("type") == "title_parcel_received")
    datas = []
    for e in eventos:
        m, tp = _meta(e), e.get("type")
        v = _valor(m)
        conta = v > 0 and ((tp == "order_created" and m.get("type") == "sale") or tp == "title_parcel_received"
                           or (tp == "order_created" and m.get("type") == "order" and str(e.get("created_at") or "")[:10] in pago_dia))
        if conta:
            quando = _utc(str(e.get("created_at") or "").replace(" ", "T") + "-03:00")   # linha do tempo vem em horario de SP
            if quando:
                datas.append(quando)
    return sorted(datas)

def cliente_antes(origem_cad, compras, quando):
    """Prova de que ja era cliente ANTES de 'quando' (datetime UTC), ou None."""
    if ZANDU.search(origem_cad or ""):
        return "veio do sistema antigo (%s)" % origem_cad
    antes = [c for c in compras if quando and c < quando - dt.timedelta(hours=1)]
    if antes:
        return "compra no CE em %s" % (antes[0] - dt.timedelta(hours=3)).strftime("%d/%m/%Y")
    return None

# ---------------------------------------------------------------- chegadas
def _fone_opp(o):
    c = o.get("customer") or {}
    ph = c.get("phone")
    return _cruz._fone(ph.get("number") if isinstance(ph, dict) else ph)

def chegadas_do(ops, ficha, ms):
    """Lista de chegadas [{uuid, criado(UTC iso), ms}] em ordem. Cada oportunidade e uma chegada; sem oportunidade,
    a 1a mensagem da ficha e a chegada. As mensagens de cada chegada vao de (criado - 3 dias) ate a proxima chegada."""
    base = sorted([o for o in ops if _utc(o.get("created_at"))], key=lambda o: _utc(o.get("created_at")))
    ch = [{"uuid": o.get("uuid"), "criado": _utc(o.get("created_at")), "funil": o.get("pipeline_name")} for o in base]
    if not ch:
        ini = _utc((ficha or {}).get("primeira_chegada")) or (_utc(ms[0][0]) if ms else None)
        ch = [{"uuid": None, "criado": ini, "funil": None}]
    for i, c in enumerate(ch):
        de = (c["criado"] - FOLGA) if (c["criado"] and i > 0) else None     # a 1a chegada pega tudo de antes
        ate = (ch[i + 1]["criado"] - FOLGA) if i + 1 < len(ch) and ch[i + 1]["criado"] else None
        c["ms"] = [m for m in (ms or []) if (de is None or (_utc(m[0]) or de) >= de) and (ate is None or (_utc(m[0]) or ate) < ate)]
        # inicio da chegada = 1a mensagem do lead nela (a oportunidade as vezes so e aberta no dia da venda)
        datas = [d for d in (_utc(m[0]) for m in c["ms"] if m[1] == "lead") if d]
        c["inicio"] = min(([c["criado"]] if c["criado"] else []) + datas) if (c["criado"] or datas) else None
    return ch

def _ovr_da(chs, ovr):
    """Indice da chegada a que a correcao da gestao se aplica: a ultima criada antes da correcao."""
    if not ovr:
        return None
    em = _utc(ovr.get("em"))
    idx = len(chs) - 1
    if em:
        ant = [i for i, c in enumerate(chs) if c["criado"] and c["criado"] <= em + FOLGA]
        idx = ant[-1] if ant else 0
    return idx

def avaliar(fi, ms, ops, ovr, manual, origem_cad, compras):
    """Todas as chegadas de um contato -> {"chegadas": [...], + campos da ultima chegada no topo}."""
    chs = chegadas_do(ops, fi, ms)
    io = _ovr_da(chs, ovr)
    out = []
    for i, c in enumerate(chs):
        cli = cliente_antes(origem_cad, compras, c["inicio"]) if c["inicio"] else (
            "veio do sistema antigo (%s)" % origem_cad if ZANDU.search(origem_cad or "") else None)
        r = decide(fi, c["ms"], ovr if i == io else None, cli, manual, primeira=(i == 0))
        r.update({"uuid": c["uuid"], "criado": c["criado"].isoformat() + "Z" if c["criado"] else None, "funil": c["funil"]})
        out.append(r)
    topo = dict(out[-1]) if out else _r(None, "", None)
    topo["chegadas"] = out
    # 03/12 v5: ja comprou alguma vez (para o termometro saber quem e cliente pela mesma regra)
    topo["comprou"] = bool(compras) or bool(ZANDU.search(origem_cad or ""))
    topo["primeira_compra"] = (compras[0].isoformat() + "Z") if compras else None
    return topo

# ---------------------------------------------------------------- rodada
_MEM = {"salvo": None, "ts": 0.0, "ler_ts": 0.0, "falta": False}
INTERVALO = 30 * 60      # calculo completo no maximo a cada 30 min (o painel ja le escuta_leads o tempo todo)

def atualizar(db=None, opps=None, limite=150):
    """Recalcula quem mudou e grava escuta_origem_lead/{fone}. -> {fone: resultado} (todos, novos e guardados)."""
    import time as _t
    db = db or _fw._get_db()
    if _MEM["salvo"] is None:
        _MEM["salvo"] = {d.id: (d.to_dict() or {}) for d in db.collection("escuta_origem_lead").stream()}
    salvo = _MEM["salvo"]
    if _t.time() - _MEM["ts"] < INTERVALO and salvo and not _MEM.get("falta"):
        return dict(salvo)
    _MEM["ts"] = _t.time()
    agora = dt.datetime.utcnow().isoformat(timespec="seconds") + "Z"
    try:
        fichas = {d.id: (d.to_dict() or {}) for d in db.collection("escuta_leads").stream()}
        ovr = {d.id: (d.to_dict() or {}) for d in db.collection("mkt_origem_override").stream()}
        manual = {d.id: (d.to_dict() or {}).get("tipo") for d in db.collection("escuta_tipo_manual").stream()}
    except Exception as e:
        ST.update({"ok": False, "erro": repr(e)[:150]})
        return dict(salvo)
    ops_de = {}
    for o in (opps or []):
        f = _fone_opp(o)
        if f:
            ops_de.setdefault(f, []).append(o)
    fones = set(fichas) | set(ops_de)
    recalc, falhas, porigem, rev = 0, 0, {}, 0
    for f in sorted(fones):
        fi = fichas.get(f) or {}
        ops = ops_de.get(f) or []
        pac = any((o.get("customer") or {}).get("entity_type") == "patient" for o in ops)
        cid = next((o.get("customer_id") for o in ops if o.get("customer_id")), None)
        carimbo = hashlib.sha1(json.dumps([VERSAO, fi.get("ultima_msg_em"), fi.get("ia_em"), fi.get("origem_codigo"),
                                           fi.get("campanha_tintim"), fi.get("tipo_contato"), fi.get("interno"),
                                           fi.get("primeira_msg_lead"), ovr.get(f), manual.get(f), pac,
                                           sorted((o.get("uuid"), str(o.get("created_at"))) for o in ops)],
                                          sort_keys=True, default=str).encode()).hexdigest()[:16]
        s = salvo.get(f)
        if s and s.get("carimbo") == carimbo:
            continue
        if recalc >= limite:
            continue     # passou do limite da rodada: fica o guardado, recalcula na proxima
        recalc += 1
        try:
            ms = msgs(db, f) if fi else []
            origem_cad, compras = compras_ce(cid) if pac else ("", [])   # lead que nunca foi paciente nunca comprou
            r = avaliar(fi, ms, ops, ovr.get(f), manual.get(f), origem_cad, compras)
            r.update({"carimbo": carimbo, "decidido_em": agora, "fone": f})
            db.collection("escuta_origem_lead").document(f).set(r)
            salvo[f] = r
        except Exception as e:
            falhas += 1
            print("[origem_regra] %s: %r" % (f[-4:], e), flush=True)
    _MEM["falta"] = recalc >= limite
    for r in salvo.values():
        for c in (r.get("chegadas") or [r]):
            k = c.get("origem") or ("fora" if c.get("grupo") == "fora" else "sem origem")
            porigem[k] = porigem.get(k, 0) + 1
            rev += 1 if c.get("revisar") else 0
    ST.update({"ultima": agora, "ok": True, "erro": None, "contatos": len(salvo), "recalculados": recalc, "falhas": falhas,
               "pendentes": sum(1 for f in fones if f not in salvo), "por_origem": porigem, "revisar": rev})
    return dict(salvo)

def comprou(fone):
    """True/False pela regra (compra de verdade ou sistema antigo); None se a regra esta desligada ou ainda nao calculou."""
    if not fone or not usar():
        return None
    import time as _t
    try:   # chamado para cada contato do termometro: le o guardado sem copiar (recarrega no maximo a cada 10 min)
        if _MEM["salvo"] is None or _t.time() - _MEM["ler_ts"] >= 600:
            ler()
        r = (_MEM["salvo"] or {}).get(fone)
    except Exception:
        return None
    if not r or "comprou" not in r:
        return None
    return bool(r.get("comprou"))

def ler(db=None):
    """Resultado guardado de todos os contatos: {fone: resultado}. Le do Firestore no maximo a cada 10 min."""
    import time as _t
    if _MEM["salvo"] is not None and _t.time() - _MEM["ler_ts"] < 600:
        return dict(_MEM["salvo"])
    db = db or _fw._get_db()
    _MEM["salvo"] = {d.id: (d.to_dict() or {}) for d in db.collection("escuta_origem_lead").stream()}
    _MEM["ler_ts"] = _t.time()
    return dict(_MEM["salvo"])

def da_oportunidade(r, uuid):
    """Resultado da chegada de uma oportunidade (ou o da ultima chegada, se nao achar)."""
    for c in (r or {}).get("chegadas") or []:
        if c.get("uuid") == uuid:
            return c
    return r or {}

def da_chegada(r, dia_sp):
    """Resultado da chegada mais proxima de uma data de chegada do painel (AAAA-MM-DD, horario de SP)."""
    chs = (r or {}).get("chegadas") or []
    if not chs or not dia_sp:
        return r or {}
    try:
        lim = dt.datetime.fromisoformat(dia_sp) + dt.timedelta(days=1, hours=3) + FOLGA
    except Exception:
        return r
    ant = [c for c in chs if c.get("criado") and (_utc(c["criado"]) or lim) <= lim]
    return ant[-1] if ant else chs[0]
