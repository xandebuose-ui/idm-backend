"""Relatorios comerciais diarios (27/11/2026), aprovados pelo Xandao. SO LEITURA do banco, sem chamada de IA.

- narrativa(d):       mensagem 2 do Diario (06h45): o que aconteceu com cada lead que chegou no dia d.
- mensagem1(r):       mensagem 1 do Diario (placar + acoes de hoje com nome e telefone completos), a partir do gerar().
- alinhamento(d):     10h30, um por vendedora (Julia, Isadora) + o completo para o Xandao.
                      Blocos: novos de ontem / antigos que conversaram ontem / parados (todos) + pauta.
                      Cada lead: nome e telefone completos, erros um por linha com horario, "Como deveria".
- resumao(d):         12h30, so Xandao: placar por vendedora, erros mais repetidos, execucao comprovada, compromisso.
- lembrete_equipe():  18h30, pede "ok" a Julia e Isadora para a janela de 24h do WhatsApp nao fechar.

Regras combinadas:
- O periodo do Xandao (login Alexandre Buose antes de a vendedora assumir) NAO entra no alinhamento.
- Demora = de quem estava atendendo na hora (Julia de manha, Isadora a partir de ISADORA_CHEGA).
- Lead nunca respondido = de quem estava no turno quando ele chegou.
- Dono = ultima vendedora (Julia/Isadora) que escreveu na conversa; senao, o turno da chegada.
- Repeticao: escuta_alinhamento/{dia} guarda {fone|erro: dias seguidos} para o marcador de repeticao.
"""
import os, re, json, datetime as dt
from collections import Counter, defaultdict
import firebase_writer as _fw

COLL = os.environ.get("ALINHAMENTO_COLL", "escuta_alinhamento")
ISADORA_CHEGA = os.environ.get("ISADORA_CHEGA", "13:30")          # HH:MM, inicio do turno da Isadora
SLA_1A_MIN = int(os.environ.get("SLA_1A_MIN", "15"))
VENDEDORAS = ("julia", "isadora")
NOME_V = {"julia": "Julia", "isadora": "Isadora"}
FORA = ("fornecedor_parceiro", "teste_interno", "equipe_interna", "spam", "sem_telefone")
SEM_OPP_OK = ("laser_depilacao", "laser_outros")                    # dispensados de oportunidade (26/11)
PROVISORIO = "AGUARDANDO QUALIFICA"
TEMP_ORD = {"quente": 0, "agendado": 1, "cross_sell": 2, "morno": 3, "frio": 4}

# ---------------------------------------------------------------- erros: rotulo e "Como deveria" (texto fixo)
ERROS = {
    "t_1a": ("1ª resposta em {v} min (meta {sla} min)", "Responder em até 15 min no horário comercial. Lead que espera esfria."),
    "t_esperando": ("Lead esperando resposta há {v} (desde {q})", "Responder agora. Toda mensagem do lead precisa de retorno no mesmo turno."),
    "t_2o_toque": ("Sem 2º toque há {v} (última mensagem da equipe: {q})", "Retomar com uma pergunta concreta e 2 horários de Avaliação. Nunca deixar passar de 24h."),
    "p_preco": ("Passou valor fechado em vez de faixa", "Quando pedirem preço, passe a faixa \"de X a Y\" e diga que o valor final sai na Avaliação, já oferecendo 2 horários."),
    "t_retomada_fraca": ("Retomada fraca depois que a lead esfriou (desde {q})", "Retomar no mesmo dia ou no seguinte com ligação, áudio ou 2 horários. Mensagem longa não conta como retomada."),
    "p_avaliacao": ("Lead decidindo e sem convite para a Avaliação com 2 horários", "Toda conversa termina num convite: \"tenho dia X às Y ou dia Z às W para sua Avaliação, qual fica melhor?\""),
    "p_outra_coisa": ("Ofereceu outra coisa no lugar da Avaliação (sessão, cortesia)", "O próximo passo é sempre a Avaliação com a Dra. Dayane. Cortesia e sessão vêm depois dela."),
    "p_cidade": ("Não perguntou cidade ou bairro", "Perguntar onde a pessoa mora logo no início, para saber se Barueri é viável."),
    "p_origem": ("Não perguntou como conheceu o Instituto", "Perguntar a origem quando a 1ª mensagem não for de anúncio."),
    "p_cirurgia": ("Lead de pós-op sem pergunta sobre a cirurgia", "Perguntar qual cirurgia fez e há quanto tempo. É o que define o protocolo e a urgência."),
    "p_truncada": ("Mensagem com erro ou truncada", "Reler a mensagem antes de enviar."),
    "p_tom": ("Tom frio ou robótico", "Chamar pelo nome, acolher a queixa antes de explicar o tratamento."),
    "p_info": ("Passou informação incorreta", "Conferir no manual antes de responder. Na dúvida, perguntar à gestão."),
    "c_sem_opp": ("Sem oportunidade no CRM há {v} (regra: 2h)", "Abrir a oportunidade agora, com o orçamento provisório."),
    "c_sem_tarefa": ("Oportunidade em {q}, sem tarefa e sem agendamento", "Criar tarefa com data (ligar, nova abordagem) ou agendar. Desistiu? Mover para Perdido com motivo."),
    "c_etapa": ("A conversa está {q} e o CRM continua em {v}", "Atualizar a etapa no CRM para refletir a conversa."),
    "c_cadastro": ("Cadastro sem nome completo (\"{v}\")", "Perguntar o nome completo e corrigir o cadastro no CE."),
    "c_encerrar": ("Lead {v} e a conversa não foi encerrada (última mensagem é da cliente ou falta o Perdido)",
                   "Mandar mensagem de agradecimento e marcar Perdido no CRM. Se ela adiou, dizer quando vamos retomar e criar tarefa com a data. A última mensagem nunca é da cliente."),
}
NIVEL = {"t_1a": "🔴", "t_esperando": "🔴", "t_2o_toque": "🔴", "t_retomada_fraca": "🔴", "p_avaliacao": "🔴", "p_preco": "🔴",
         "p_outra_coisa": "🔴", "c_encerrar": "🔴", "c_sem_opp": "🟡", "c_sem_tarefa": "🟡", "c_etapa": "🟡", "p_cirurgia": "🟡", "p_truncada": "🟡",
         "p_tom": "🟡", "p_info": "🟡", "p_cidade": "⚪", "p_origem": "⚪", "c_cadastro": "⚪"}
_ORD = {"🔴": 0, "🟡": 1, "⚪": 2}
DADO = {"p_cidade": "cidade", "p_origem": "origem", "c_cadastro": "nome completo"}
SELLERS = {}
for _p in os.environ.get("SELLERS_MAP", "96854:Julia Ignácio,103957:Isadora Rodrigues Santos,96191:Sem dona (fila)").split(","):
    if ":" in _p:
        _k, _v = _p.split(":", 1)
        SELLERS[_k.strip()] = _v.strip()
MUTIRAO_INI = os.environ.get("MUTIRAO_INICIO", "2026-11-30")
MUTIRAO_FIM = os.environ.get("MUTIRAO_FIM", "2026-12-04")
CURTO = {"t_retomada_fraca": "Retomada fraca depois que a lead esfriou", "t_1a": "1ª resposta acima de 15 min", "t_esperando": "Lead esperando resposta da equipe", "t_2o_toque": "Sem 2º toque em 24h",
         "p_preco": "Valor fechado em vez de faixa", "p_avaliacao": "Lead decidindo sem convite com 2 horários",
         "p_outra_coisa": "Ofereceu outra coisa no lugar da Avaliação", "p_cidade": "Não perguntou cidade ou bairro",
         "p_origem": "Não perguntou a origem", "p_cirurgia": "Pós-op sem pergunta da cirurgia", "p_truncada": "Mensagem com erro ou truncada",
         "p_tom": "Tom frio ou robótico", "p_info": "Informação incorreta", "c_sem_opp": "Lead sem oportunidade no CRM",
         "c_sem_tarefa": "Oportunidade sem tarefa nem agendamento", "c_etapa": "Etapa do CRM desatualizada", "c_cadastro": "Cadastro sem nome completo", "c_encerrar": "Conversa não encerrada (agradecer e Perdido)"}
FALHA_IA = {"passou_preco_fechado": "p_preco", "nao_conduziu_para_avaliacao": "p_avaliacao", "nao_perguntou_cidade_bairro": "p_cidade",
            "tom_frio_ou_robotico": "p_tom", "informacao_incorreta": "p_info",
            "ofereceu_outra_coisa_no_lugar_da_avaliacao": "p_outra_coisa", "mensagem_com_erro_ou_truncada": "p_truncada",
            "pos_op_sem_pergunta_cirurgia": "p_cirurgia"}

# ---------------------------------------------------------------- utilitarios
def _sp_now():
    return dt.datetime.utcnow() - dt.timedelta(hours=3)

def _sp(iso):
    if not iso:
        return None
    try:
        s = str(iso).replace("Z", "+00:00")
        x = dt.datetime.fromisoformat(s[:19])
        return x - dt.timedelta(hours=3) if ("+00" in s or "Z" in str(iso)) else x
    except Exception:
        return None

def _hm(x):
    return "%02dh%02d" % (x.hour, x.minute) if x else "?"

def _dhm(x, ref_dia=None):
    if not x:
        return "?"
    return _hm(x) if ref_dia and x.date().isoformat() == ref_dia else "%s %s" % (x.strftime("%d/%m"), _hm(x))

def _dur(h):
    h = float(h or 0)
    return "%d min" % int(h * 60) if h < 1 else ("%dh" % int(h) if h < 48 else "%d dias" % int(h // 24))

def _vkey(nome):
    n = (nome or "").strip().lower()
    for v in VENDEDORAS:
        if n.startswith(v) or n.startswith(v.replace("i", "í", 1)):
            return v
    return None

def _turno(x):
    """Quem estava no atendimento num horario (SP)."""
    if not x:
        return "julia"
    hh, mm = [int(p) for p in ISADORA_CHEGA.split(":")]
    return "isadora" if (x.hour, x.minute) >= (hh, mm) else "julia"

def _fmt_tel(fone, crm_nat=None):
    if crm_nat:
        return re.sub(r"^\+55\s*", "", crm_nat)
    f = re.sub(r"\D", "", str(fone or ""))
    if len(f) == 10:
        return "(%s) 9%s-%s" % (f[:2], f[2:6], f[6:])
    return f or "?"

def _nome_incompleto(n):
    n = (n or "").strip()
    if not n or n.startswith("Lead (") or n.startswith("+") or re.fullmatch(r"[\W\d_]+", n):
        return True
    return len([p for p in re.split(r"\s+", n) if re.search(r"[A-Za-zÀ-ÿ]", p)]) < 2

# ---------------------------------------------------------------- carga
def _carregar():
    db = _fw._get_db()
    leads = [d.to_dict() or {} for d in db.collection("escuta_leads").stream()]
    crm_nome = {}
    for d in db.collection(os.environ.get("ESCUTA_CRM_COLL", "escuta_crm")).stream():
        if d.id == "mapa":
            continue
        o = d.to_dict() or {}
        try:
            r = json.loads(o.get("raw") or "{}")
        except Exception:
            r = {}
        cu = r.get("customer") or {}
        ph = cu.get("phone") or {}
        crm_nome[o.get("uuid") or d.id] = (cu.get("name"), ph.get("national_number") if isinstance(ph, dict) else None, r)
        crm_nome[(o.get("uuid") or d.id) + "|seller"] = SELLERS.get(str(r.get("seller_id") or ""), o.get("vendedor"))
    term = db.collection(os.environ.get("TERM_COLL", "escuta_termometro")).document("atual").get().to_dict() or {}
    temp = {}
    for b in ("quente", "agendado", "morno", "frio", "cross_sell", "responder_agora"):
        for it in term.get(b) or []:
            if it.get("escalado"):
                continue
            if b == "responder_agora":      # 01/12: guarda a temperatura real do lead, nao o nome da coluna
                b = it.get("temperatura") or "morno"
            f = re.sub(r"\D", "", str(it.get("telefone") or ""))
            if f.startswith("55"):
                f = f[2:]
            f = f[:2] + f[-8:] if len(f) >= 10 else f
            temp[f] = (b, it.get("motivo") or "")
            if it.get("acao"):
                temp["_acao|" + f] = it["acao"]
    return db, leads, crm_nome, temp

def _msgs(db, fone, desde_mes=None):
    out = []
    doc = db.collection("escuta_conversas").document(fone)
    for sub in doc.collections():
        if desde_mes and sub.id.startswith("msgs_") and sub.id[5:] < desde_mes:
            continue
        for m in sub.stream():
            x = m.to_dict() or {}
            x["_t"] = _sp(x.get("data") or x.get("data_raw"))
            out.append(x)
    out.sort(key=lambda x: x["_t"] or dt.datetime.min)
    return out

# ---------------------------------------------------------------- ficha do lead + erros
def _ficha(db, l, crm_nome, temp, d, msgs):
    fone = l.get("fone")
    crm = l.get("crm") or {}
    nm, nat, raw = crm_nome.get(crm.get("uuid"), (None, None, {}))
    nome = (nm or l.get("nome") or fone or "?").strip()
    ia = l.get("ia") or {}
    tp, motivo = temp.get(fone, (None, ""))
    eq = [m for m in msgs if m.get("de") == "equipe"]
    vend = [m for m in eq if _vkey(m.get("remetente"))]
    chegada = _sp(l.get("primeira_chegada")) or (msgs[0]["_t"] if msgs else None)
    dono_crm = _vkey(crm_nome.get(str(crm.get("uuid")) + "|seller") or crm.get("vendedor"))
    if dono_crm:
        dono, dono_ok = dono_crm, True
    else:
        dono = _vkey(vend[-1].get("remetente")) if vend else (_vkey((l.get("conduta") or {}).get("atendente")) or _turno(chegada))
        dono_ok = False
    lead_txt = [m for m in msgs if m.get("de") == "lead" and str(m.get("texto") or m.get("content") or "").strip()
                and str(m.get("tipo") or "text") in ("text", "audio") and str(m.get("texto") or "") not in ("unsupported", "text")]
    fd = re.sub(r"\D", "", str(fone or ""))
    ruido = None
    if re.search(r"fornecedor|distribuidora|ltda|representante|\bme\b|eireli", (nm or l.get("nome") or "").lower()):
        ruido = "parece fornecedor ou empresa"
    elif fd[2:6] in ("4003", "4004", "3003", "0800") or fd.startswith("0800"):
        ruido = "número de empresa"
    elif (nm or l.get("nome") or "").strip().startswith("+") and not (nm or l.get("nome") or "").strip().startswith("+55"):
        ruido = "número do exterior"
    elif not lead_txt and _nome_incompleto(nm or l.get("nome")):
        ruido = "sem mensagem legível do contato"
    mom = {(x.get("tipo") if isinstance(x, dict) else str(x)) for x in (ia.get("momentos") or [])}
    ponto = (ia.get("intencao") in ("quer_preco", "quer_agendar") or tp in ("quente", "agendado")
             or bool(mom & {"pediu_preco", "objecao_preco", "pediu_agendamento", "sumiu_apos_preco", "pediu_desconto"}))
    # inicio do periodo da vendedora (o que vem antes, no login do Xandao, nao entra)
    ini_v = vend[0]["_t"] if vend else None
    erros = []

    def add(k, v="", q="", quem=None):
        erros.append((k, v, q, quem))

    # tempo: 1a resposta (so se quem respondeu foi uma vendedora, em horario comercial)
    pr = next((m for m in eq if m.get("remetente") or m.get("texto")), None)
    if chegada and pr and pr["_t"] and chegada.date().isoformat() == d:
        mins = (pr["_t"] - chegada).total_seconds() / 60
        quem_resp = _vkey(pr.get("remetente"))
        if mins > SLA_1A_MIN and 9 <= chegada.hour < 19 and chegada.weekday() < 6 and (quem_resp or not pr.get("remetente")):
            add("t_1a", "%d" % mins, quem=_turno(chegada))
    hd = float(l.get("horas_desde_ultima") or 0)
    ult = msgs[-1] if msgs else None
    if l.get("esperando") == "equipe" and hd >= 2 and ult:
        add("t_esperando", _dur(hd), _dhm(ult["_t"], d))
    elif l.get("esperando") == "lead" and hd >= 24 and eq:
        ult_lead = max((m["_t"] for m in msgs if m.get("de") == "lead" and m["_t"]), default=None)
        apos = [m for m in eq if m["_t"] and ult_lead and m["_t"] > ult_lead]
        if ponto and apos:
            forte = any(str(m.get("tipo")) == "audio" or re.search(r"\b\d{1,2}\s?(h|:\d{2})\b", str(m.get("texto") or ""))
                        for m in apos)
            if not forte:
                add("t_retomada_fraca", "", _dhm(apos[0]["_t"], d))
        else:
            add("t_2o_toque", _dur(hd), _dhm(eq[-1]["_t"], d))
    # processo: o que a leitura existente ja registrou
    vistos = set()
    for f in ia.get("abordagem_falhas") or []:
        k = FALHA_IA.get(f)
        if k and k not in vistos:
            vistos.add(k); add(k)
    cr = l.get("nota_criterios") or ia.get("criterios") or {}
    if cr.get("convidou_avaliacao_2_horarios") == "nao" and "p_avaliacao" not in vistos:
        vistos.add("p_avaliacao"); add("p_avaliacao")
    if not ponto:
        erros[:] = [e for e in erros if e[0] != "p_avaliacao"]
    if cr.get("perguntou_cidade_bairro") == "nao" and "p_cidade" not in vistos:
        vistos.add("p_cidade"); add("p_cidade")
    if cr.get("perguntou_origem") == "nao" and "p_origem" not in vistos and (l.get("origem_codigo") or "") in ("", "nao_informada"):
        vistos.add("p_origem"); add("p_origem")
    # crm
    serv = set(ia.get("servicos") or [])
    if l.get("situacao_crm") == "sem_oportunidade" and not (serv & set(SEM_OPP_OK)) and chegada:
        h = (_sp_now() - chegada).total_seconds() / 3600
        if h >= 2:
            add("c_sem_opp", _dur(h))
    pp = l.get("proximo_passo") or {}
    if crm.get("estagio") and not pp.get("ok") and tp != "agendado" and "oportunidade_sem_tarefa" in (l.get("furos") or []):
        add("c_sem_tarefa", "", crm.get("estagio"))
    if tp in ("quente", "agendado") and crm.get("estagio") in ("Entrada", "Qualificação"):
        add("c_etapa", crm.get("estagio"), "em fase de horário/agendamento" if tp == "agendado" else "quente")
    if _nome_incompleto(nome):
        add("c_cadastro", nome[:30])
    _ac = temp.get("_acao|" + str(fone))     # 01/12: recusou/adiou sem encerramento ha 1 dia ou mais
    if _ac and hd >= 24:
        erros[:] = [e for e in erros if e[0] not in ("t_esperando", "t_2o_toque", "t_retomada_fraca", "p_avaliacao")]
        add("c_encerrar", "recusou" if _ac == "encerrar" else "adiou")
    return {"fone": fone, "nome": nome, "tel": _fmt_tel(fone, nat), "dono": dono, "temp": tp, "motivo": motivo,
            "estagio": crm.get("estagio") or ("sem oportunidade" if l.get("situacao_crm") == "sem_oportunidade" else "?"),
            "origem": l.get("campanha_tintim") or l.get("origem") or "", "servicos": [s for s in serv if s != "nenhum_identificado"],
            "resumo": ia.get("resumo") or "", "erros": erros, "chegada": chegada, "horas": hd,
            "esperando": l.get("esperando"), "msgs_eq": len(eq), "ini_v": ini_v, "dono_ok": dono_ok, "ruido": ruido,
            "ponto": ponto, "ult_eq": eq[-1]["_t"] if eq else None,
            "t1min": (l.get("conduta") or {}).get("primeira_resposta_min")}

def _universo(leads):
    return [l for l in leads if l.get("fone") and l.get("tipo_contato") not in FORA and l.get("identidade") != "cliente"
            and l.get("situacao_crm") in ("em_andamento", "sem_oportunidade")]

def _conversou_no_dia(msgs, d):
    return any(m["_t"] and m["_t"].date().isoformat() == d and m.get("de") in ("lead", "equipe") for m in msgs)

def _origem_curta(o):
    m = re.search(r"CAM\s*\d+", o or "")
    return m.group(0) if m else (o or "origem não informada")[:30]

def _serv_txt(s):
    M = {"pos_op_corporal": "pós-op corporal", "pos_op_facial": "pós-op facial", "drenagem_linfatica": "drenagem", "massagem_spa": "spa/massagem",
         "estetica_corporal": "estética corporal", "estetica_facial": "estética facial", "laser_depilacao": "depilação a laser",
         "pre_operatorio": "pré-operatório", "laser_outros": "laser"}
    return ", ".join(M.get(x, x) for x in s[:2]) or "assunto não identificado"

# ---------------------------------------------------------------- montagem do alinhamento
def montar(d=None):
    d = d or (_sp_now().date() - dt.timedelta(days=1)).isoformat()
    db, leads, crm_nome, temp = _carregar()
    uni = _universo(leads)
    mes = d[:7]
    mes_ant = (dt.date.fromisoformat(d).replace(day=1) - dt.timedelta(days=1)).isoformat()[:7]
    fichas = []
    for l in uni:
        ms = _msgs(db, l["fone"], mes_ant)
        f = _ficha(db, l, crm_nome, temp, d, ms)
        if l.get("data_chegada_sp") == d:
            f["bloco"] = 1
        elif _conversou_no_dia(ms, d):
            f["bloco"] = 2
        else:
            f["bloco"] = 3
            f["erros"] = [e for e in f["erros"] if e[0][0] in "tc"]
        fichas.append(f)
    # repeticao
    ant = (dt.date.fromisoformat(d) - dt.timedelta(days=1)).isoformat()
    prev = (db.collection(COLL).document(ant).get().to_dict() or {}).get("rep") or {}
    rep = {}
    for f in fichas:
        for k, _, _, _ in f["erros"]:
            kk = "%s|%s" % (f["fone"], k)
            rep[kk] = int(prev.get(kk, 0)) + 1
        f["rep"] = {k: rep["%s|%s" % (f["fone"], k)] for k, _, _, _ in f["erros"]}
    t1 = {v: [f["t1min"] for f in fichas if f["bloco"] == 1 and f["dono"] == v and f.get("t1min") is not None] for v in VENDEDORAS}
    return {"dia": d, "fichas": fichas, "rep": rep, "db": db, "t1": t1}

def _erros_de(f, v):
    return [e for e in f["erros"] if (e[3] == v) or (e[3] is None and f["dono"] == v)]

def _de(M, v):
    """Fichas com erros da vendedora v (cada ficha recebe so os erros dela)."""
    out = []
    for f in M["fichas"]:
        if f.get("ruido"):
            continue
        ev = sorted(_erros_de(f, v), key=lambda e: _ORD[NIVEL.get(e[0], "🟡")])
        if any(NIVEL.get(e[0]) in ("🔴", "🟡") for e in ev):
            out.append(dict(f, erros=ev))
    return out

def _ruido_de(M, v):
    return [f for f in M["fichas"] if f.get("ruido") and f["dono"] == v]

def _acao(f):
    ks = [e[0] for e in f["erros"]]
    if "t_esperando" in ks:
        return "Responder agora."
    if "c_sem_opp" in ks:
        return "Abrir a oportunidade e responder."
    if f["temp"] in ("quente", "agendado") or f.get("ponto"):
        return "Retomar hoje com ligação ou áudio e 2 horários de Avaliação."
    if f["horas"] >= 24 * 10:
        return "Decidir hoje: retomar com 2 horários, Perdido com motivo ou Desqualificado."
    return "Retomar hoje com uma pergunta concreta e 2 horários."

def _cartao(f, n, d):
    L = ["*%d. %s* · *%s*" % (n, f["nome"], f["tel"])]
    sub = "%s · %s · %s" % (_origem_curta(f["origem"]), _serv_txt(f["servicos"]), f["estagio"])
    if f["bloco"] == 3:
        sub += " · parado há %s" % _dur(f["horas"])
    L.append(sub)
    if not f.get("dono_ok"):
        L.append("_dona deduzida pela conversa: a oportunidade está sem vendedora no CRM_")
    comos, dado = [], []
    for k, v, q, _ in f["erros"]:
        nv = NIVEL.get(k, "🟡")
        if nv == "⚪":
            dado.append(DADO.get(k, k)); continue
        rot = ERROS[k][0].format(v=v, q=q, sla=SLA_1A_MIN)
        r = f["rep"].get(k, 1)
        selo = ""
        try:   # 28/11 (frente da calibracao): erro que mais custa lead
            import calib_semana as _cs
            pe, le = _cs.custo_erros().get(k, (0, 0))
            if pe >= 2:
                selo = "  ⚠️ este erro já custou %d leads" % pe
        except Exception:
            pass
        L.append("%s %s%s%s" % (nv, rot, "  🔁 %dº dia" % r if r >= 2 else "", selo))
        if f["bloco"] != 3 and ERROS[k][1] not in comos:
            comos.append(ERROS[k][1])
    if f["bloco"] == 3:
        if f.get("ult_eq"):
            L.append("Último contato da equipe: %s" % _dhm(f["ult_eq"]))
        L.append("👉 *O que fazer hoje:* " + _acao(f))
    elif comos:
        L.append("👉 *Como deveria:* " + " ".join(comos[:2]))
    if dado:
        L.append("⚪ Completar no cadastro: " + ", ".join(dado))
    return "\n".join(L)

_BLOCOS = {1: "🆕 *LEADS NOVOS DE ONTEM*", 2: "💬 *LEADS ANTIGOS QUE CONVERSARAM ONTEM*", 3: "⏸️ *LEADS PARADOS*"}

def texto_vendedora(M, v, para_gestao=False):
    d = M["dia"]
    dd = dt.date.fromisoformat(d)
    fs = _de(M, v)
    ok = sum(1 for f in M["fichas"] if f["dono"] == v and not _erros_de(f, v))
    T = ["*IDM · %s · %s %s*" % ("Alinhamento de " + NOME_V[v] if para_gestao else "Seu alinhamento, " + NOME_V[v],
                                 ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"][dd.weekday()], dd.strftime("%d/%m")),
         "_%d leads com ponto de ajuste · %d sem pendência. Vamos conversar no alinhamento da tarde._" % (len(fs), ok)]
    msgs = []
    for b in (1, 2, 3):
        bl = [f for f in fs if f["bloco"] == b]
        if b == 3:
            bl.sort(key=lambda f: (TEMP_ORD.get(f["temp"], 5), -f["horas"]))
        else:
            bl.sort(key=lambda f: -len(f["erros"]))
        if not bl:
            continue
        cab = "%s (%d)" % (_BLOCOS[b], len(bl))
        parte = [cab] + [_cartao(f, i + 1, d) for i, f in enumerate(bl)]
        msgs.append(parte)
    rz = _ruido_de(M, v)
    if rz:
        msgs.append(["🧹 *PARA TRIAR OU MARCAR \"NÃO É LEAD\"* (%d)" % len(rz),
                     "\n".join("• %s · %s · %s" % (f["nome"], f["tel"], f["ruido"]) for f in rz)])
    try:   # 27/11 (frente da calibracao): uso do termometro
        import calibracao as _calib
        _bu = _calib.bloco_alinhamento(d, v)
        if _bu:
            T += [""] + _bu
    except Exception as _eb:
        print("[alinhamento] bloco uso erro:", repr(_eb)[:100], flush=True)
    cnt = Counter(k for f in fs if f["bloco"] != 3 for k, _, _, _ in f["erros"] if NIVEL.get(k) == "🔴")
    pauta = ["💬 *Pauta de hoje*"]
    for i, (k, n) in enumerate(cnt.most_common(2)):
        pauta.append("%d. %s (%d leads)" % (i + 1, CURTO[k], n))
    # quebra em mensagens de ate ~3500 caracteres, sempre no limite de um cartao
    out, cur = [], "\n".join(T)
    for parte in msgs:
        for i, bloco in enumerate(parte):
            add = ("\n\n" if cur else "") + bloco
            if len(cur) + len(add) > 3500 and cur:
                out.append(cur)
                cur = (parte[0] + " (cont.)\n\n" if i > 0 else "") + bloco
            else:
                cur += add
    p = "\n".join(pauta)
    if len(cur) + len(p) + 2 > 3500:
        out.append(cur); cur = p
    else:
        cur += "\n\n" + p
    out.append(cur)
    return out

def _numeros(M, v):
    d = M["dia"]
    fs_v = [f for f in M["fichas"] if f["dono"] == v and not f.get("ruido")]
    # 1a resposta: mediana dos leads novos de ontem da vendedora (vem da leitura ja registrada)
    t1 = sorted(x for x in (M.get("t1") or {}).get(v, []) if x is not None)
    med = t1[len(t1) // 2] if t1 else None
    ag = None
    try:
        _col = M["db"].collection(os.environ.get("ESCUTA_CRM_ETAPAS_COLL", "escuta_crm_etapas"))
        if not list(_col.limit(1).stream()):
            raise RuntimeError("medicao ainda sem dado")
        q = M["db"].collection(os.environ.get("ESCUTA_CRM_ETAPAS_COLL", "escuta_crm_etapas")).where("para", "==", "Agendamento").stream()
        ag = sum(1 for x in q if str((x.to_dict() or {}).get("em") or "")[:10] in (d, (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat())
                 and _vkey((x.to_dict() or {}).get("vendedor")) == v and _sp((x.to_dict() or {}).get("em")) and
                 _sp((x.to_dict() or {}).get("em")).date().isoformat() == d)
    except Exception:
        ag = None
    par = sum(1 for f in _de(M, v) if f["bloco"] == 3)
    return med, ag, par

def texto_enxuto(M, v, prev_parados=None):
    """10h30 para a vendedora: uma mensagem so. 3 numeros, 5 leads para agir hoje, 1 erro para treinar."""
    d = M["dia"]
    dd = dt.date.fromisoformat(d)
    hoje = _sp_now().date()
    med, ag, par = _numeros(M, v)
    fs = _de(M, v)
    T = ["*IDM · Seu dia, %s · %s %s*" % (NOME_V[v], ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"][hoje.weekday()], hoje.strftime("%d/%m")), ""]
    T.append("*📊 Seus números de ontem*")
    T.append("• 1ª resposta (mediana): %s" % ("%d min" % med if med is not None else "sem lead novo"))
    T.append("• Leads movidos para Agendamento: %s" % (ag if ag is not None else "medição começa hoje"))
    T.append("• Leads parados: %d%s" % (par, (" (antes: %d)" % prev_parados) if prev_parados is not None else ""))
    # so o que e de agora: leads de ontem e parados ha ate 3 dias. Os esquecidos ha mais tempo sao do mutirao.
    rec = [f for f in fs if f["bloco"] != 3 or f["horas"] <= 72]
    cand = sorted(rec, key=lambda f: (0 if any(e[0] == "t_esperando" for e in f["erros"]) else 1 if f["temp"] in ("quente", "agendado") else
                                      2 if f.get("ponto") else 3 if f["bloco"] == 1 else 4, TEMP_ORD.get(f["temp"], 5), f["horas"]))
    T.append("")
    T.append("*🔥 Faça hoje, nesta ordem*")
    for i, f in enumerate(cand[:5]):
        e = f["erros"][0]
        T.append("%d. *%s* · *%s*" % (i + 1, f["nome"], f["tel"]))
        T.append("   %s %s → %s" % (NIVEL.get(e[0], "🟡"), ERROS[e[0]][0].format(v=e[1], q=e[2], sla=SLA_1A_MIN), _acao(f)))
    cnt = Counter(k for f in fs if f["bloco"] != 3 for k, _, _, _ in f["erros"] if NIVEL.get(k) == "🔴")
    if cnt:
        k, n = cnt.most_common(1)[0]
        ex = next((f for f in fs if f["bloco"] != 3 and any(e[0] == k for e in f["erros"])), None)
        T.append("")
        T.append("*🎯 Erro para treinar hoje*")
        T.append("%s (%d leads ontem)%s" % (CURTO[k], n, (". Exemplo: %s" % ex["nome"]) if ex else ""))
        T.append("👉 %s" % ERROS[k][1])
        rmax = max((M["rep"].get("%s|%s" % (f["fone"], k), 1) for f in fs), default=1)
        if rmax >= 5:
            T.append("⚠️ 5º dia seguido com este erro: entra na trava de qualidade da variável.")
        elif rmax >= 3:
            T.append("⚠️ %dº dia seguido com este erro: vamos tratar individualmente." % rmax)
    try:
        import calibracao as _calib
        _bu = _calib.bloco_alinhamento(d, v)
        if _bu:
            T += [""] + _bu
    except Exception:
        pass
    if MUTIRAO_INI <= hoje.isoformat() <= MUTIRAO_FIM:
        T.append("")
        T.append("🧹 *Mutirão dos parados:* faltam %d até sexta %s." % (par, dt.date.fromisoformat(MUTIRAO_FIM).strftime("%d/%m")))
    T.append("")
    T.append("_O detalhe lead por lead fica com o Xandão para o alinhamento da tarde._")
    T.append("_Responda *ok* para manter este canal aberto._")
    return "\n".join(T)

def texto_mutirao(M, v):
    """Lista unica dos parados da vendedora, para decidir lead por lead ate MUTIRAO_FIM."""
    fs = sorted([f for f in _de(M, v) if f["bloco"] == 3], key=lambda f: (TEMP_ORD.get(f["temp"], 5), -f["horas"]))
    fim = dt.date.fromisoformat(MUTIRAO_FIM).strftime("%d/%m")
    cab = ("*🧹 MUTIRÃO DOS PARADOS · %s · %d leads até sexta %s*\n\nPara cada lead, escolha UMA saída e registre no CRM com nota:\n"
           "1. *Retomar hoje* com ligação ou áudio e 2 horários de Avaliação\n2. *Perdido* com motivo\n3. *Desqualificado* (não é perfil, região, fornecedor)\n\n"
           "O que não for decidido até sexta, o IDM decide pela regra da cadência.") % (NOME_V[v], len(fs), fim)
    linhas = ["%d. *%s* · *%s* · %s · parado há %s" % (i + 1, f["nome"], f["tel"], f["estagio"], _dur(f["horas"])) for i, f in enumerate(fs)]
    out, cur = [], cab
    for ln in linhas:
        if len(cur) + len(ln) + 1 > 3500:
            out.append(cur); cur = "*🧹 Mutirão (cont.)*"
        cur += "\n" + ln
    out.append(cur)
    return out

def gerar_alinhamento(d=None, gravar=True):
    M = montar(d)
    try:
        prev = (M["db"].collection(COLL).document((dt.date.fromisoformat(M["dia"]) - dt.timedelta(days=1)).isoformat()).get().to_dict() or {}).get("por_vendedora") or {}
    except Exception:
        prev = {}
    enx = {v: [texto_enxuto(M, v, (prev.get(v) or {}).get("parados"))] for v in VENDEDORAS}
    res = {v: texto_vendedora(M, v) for v in VENDEDORAS}
    gest = {v: texto_vendedora(M, v, True) for v in VENDEDORAS}
    if gravar:
        resumo = {}
        for v in VENDEDORAS:
            fv = _de(M, v)
            resumo[v] = {"leads": len(fv), "parados": sum(1 for f in fv if f["bloco"] == 3),
                         "erros": dict(Counter(k for f in fv for k, _, _, _ in f["erros"])), "fones": [f["fone"] for f in fv]}
        M["db"].collection(COLL).document(M["dia"]).set({"dia": M["dia"], "rep": M["rep"], "por_vendedora": resumo,
                                                         "gerado_em": _sp_now().isoformat(timespec="seconds")})
    return {"dia": M["dia"], "vendedoras": enx, "completo": res, "gestao": gest, "M": M,
            "mutirao": {v: texto_mutirao(M, v) for v in VENDEDORAS}}

# ---------------------------------------------------------------- mensagem 2 do Diario (narrativa dos leads do dia)
def narrativa(d=None, fones_do_dia=None):
    M = montar(d)
    d = M["dia"]
    fs = [f for f in M["fichas"] if (f["fone"] in fones_do_dia) if fones_do_dia] if fones_do_dia else [f for f in M["fichas"] if f["bloco"] == 1]
    G = {"🟢 *Avançaram*": [], "🟡 *Em conversa*": [], "⚪ *Pararam na 1ª troca ou sem retorno*": [], "🔴 *Sem atendimento*": []}
    for f in fs:
        if f["msgs_eq"] == 0:
            G["🔴 *Sem atendimento*"].append(f)
        elif f["temp"] in ("agendado",) or f["estagio"] not in ("Entrada", "Qualificação", "sem oportunidade", "?"):
            G["🟢 *Avançaram*"].append(f)
        elif f["temp"] in ("quente", "morno") or f["esperando"] == "equipe":
            G["🟡 *Em conversa*"].append(f)
        else:
            G["⚪ *Pararam na 1ª troca ou sem retorno*"].append(f)
    dd = dt.date.fromisoformat(d)
    T = ["*IDM · O que aconteceu com os %d leads de %s*" % (len(fs), dd.strftime("%d/%m"))]
    for g, lst in G.items():
        if not lst:
            continue
        T.append("")
        T.append("%s (%d)" % (g, len(lst)))
        for f in lst:
            T.append("• *%s* · *%s*" % (f["nome"], f["tel"]))
            T.append("%s · %s · %s" % (_origem_curta(f["origem"]), NOME_V.get(f["dono"], "?"), f["estagio"]))
            if f["resumo"]:
                T.append(f["resumo"][:420])
            pr = [ERROS[k][0].format(v=v, q=q, sla=SLA_1A_MIN) for k, v, q, _ in f["erros"] if k in ("p_preco", "p_avaliacao", "p_outra_coisa", "c_sem_opp", "t_1a")]
            if pr:
                T.append("⚠️ " + " · ".join(pr[:3]))
    cnt = Counter(k for f in fs for k, _, _, _ in f["erros"])
    if cnt:
        T.append("")
        T.append("*👀 Padrões do dia*")
        for i, (k, n) in enumerate(cnt.most_common(4)):
            T.append("%d. %s: %d de %d leads" % (i + 1, CURTO[k], n, len(fs)))
    return "\n".join(T)

# ---------------------------------------------------------------- mensagem 1 (placar + acoes) a partir do gerar() do Diario
def mensagem1(r, M=None):
    dd_ = r.get("dados") or {}
    d = r["dia"]
    dd = dt.date.fromisoformat(d)
    M = M or montar(d)
    leads_d = dd_.get("leads_novos", 0)
    av = (dd_.get("avaliacoes_presencial") or 0) + (dd_.get("avaliacoes_online") or 0)
    T = ["*IDM · Bom dia, Xandão · %s %s*" % (["seg", "ter", "qua", "qui", "sex", "sáb", "dom"][dd.weekday()], dd.strftime("%d/%m")), ""]
    T.append("*📊 Placar de ontem*")
    T.append("• Leads: %d" % leads_d)
    T.append("• Avaliações marcadas: %d %s" % (av, "🔴" if leads_d and not av else ""))
    T.append("• Orçamentos reais: %d · %s" % (dd_.get("orcamentos", 0), "R$ {:,.2f}".format((dd_.get("orcamentos_centavos") or 0) / 100).replace(",", "X").replace(".", ",").replace("X", ".")))
    T.append("• Vendas: %d · %s" % (dd_.get("vendas", 0), "R$ {:,.2f}".format((dd_.get("vendas_centavos") or 0) / 100).replace(",", "X").replace(".", ",").replace("X", ".")))
    if dd_.get("meta_gasto"):
        T.append("• Meta: R$ %s · %d leads%s" % (("%.2f" % dd_["meta_gasto"]).replace(".", ","), dd_.get("trafego_pago_1a_msg", 0),
                                                 (" · R$ %s por lead" % ("%.2f" % dd_["cpl"]).replace(".", ",")) if dd_.get("cpl") else ""))
    if dd_.get("t1_mediana_min") is not None:
        T.append("• 1ª resposta: %d min (mediana) · %d acima de 1h" % (int(dd_["t1_mediana_min"]), dd_.get("t1_acima_1h", 0)))
    # acoes: quentes e esperando primeiro, com nome e telefone completos
    cand = [f for f in M["fichas"] if f["erros"]]
    cand.sort(key=lambda f: (0 if f["temp"] == "quente" else 1 if f["esperando"] == "equipe" else 2 if f["bloco"] == 1 else 3,
                             TEMP_ORD.get(f["temp"], 5), -f["horas"]))
    T.append("")
    T.append("*✅ Hoje, nesta ordem*")
    PRI = ["t_esperando", "t_2o_toque", "c_sem_opp", "c_etapa", "p_avaliacao", "p_preco", "p_outra_coisa", "c_sem_tarefa"]
    for i, f in enumerate(cand[:5]):
        k, v, q, _ = sorted(f["erros"], key=lambda e: PRI.index(e[0]) if e[0] in PRI else 99)[0]
        T.append("%d. *%s:* *%s* · *%s* · %s" % (i + 1, NOME_V.get(f["dono"], "?"), f["nome"], f["tel"], ERROS[k][0].format(v=v, q=q, sla=SLA_1A_MIN)))
        T.append("   → %s" % ERROS[k][1])
    par = {v: sum(1 for f in _de(M, v) if f["bloco"] == 3) for v in VENDEDORAS}
    T.append("")
    T.append("*🚨 Atenção*")
    T.append("• Leads parados: Julia %d · Isadora %d" % (par["julia"], par["isadora"]))
    T.append("• %d leads sem resposta há mais de 48h · %d clientes esperando resposta" % (dd_.get("sem_resposta_48h_mais", 0), dd_.get("sem_resposta_clientes", 0)))
    if dd_.get("aviso") or dd_.get("alertas"):
        T.append("• ⚠️ " + " | ".join((dd_.get("aviso") or []) + (dd_.get("alertas") or []))[:200])
    T.append("")
    T.append("_A mensagem seguinte traz o que aconteceu com cada lead de ontem. O relatório completo (funis, origem, mês) continua no IDM._")
    T.append("_Responda *ok* para manter este canal aberto._")
    return "\n".join(T)

# ---------------------------------------------------------------- resumao 12h30 (so Xandao)
def resumao(d=None):
    d = d or (_sp_now().date() - dt.timedelta(days=1)).isoformat()
    db = _fw._get_db()
    hoje = db.collection(COLL).document(d).get().to_dict() or {}
    hist = []
    for i in range(1, 8):
        di = (dt.date.fromisoformat(d) - dt.timedelta(days=i)).isoformat()
        hist.append((di, db.collection(COLL).document(di).get().to_dict() or {}))
    pv = hoje.get("por_vendedora") or {}
    T = ["*IDM · Resumão do alinhamento · %s*" % dt.date.fromisoformat(d).strftime("%d/%m"), ""]
    for v in VENDEDORAS:
        x = pv.get(v) or {}
        ontem = (hist[0][1].get("por_vendedora") or {}).get(v) or {}
        sem = next(((h.get("por_vendedora") or {}).get(v) for _, h in reversed(hist) if (h.get("por_vendedora") or {}).get(v)), {})
        T.append("*%s*" % NOME_V[v].upper())
        T.append("• Leads com pendência: %d (ontem %s · 7 dias atrás %s)" % (x.get("leads", 0), ontem.get("leads", "sem dado"), sem.get("leads", "sem dado") if sem else "sem dado"))
        T.append("• Parados: %d" % x.get("parados", 0))
        # execucao comprovada: dos leads cobrados no alinhamento anterior, quantos tiveram mensagem da equipe depois das 10h30
        cob = ontem.get("fones") or []
        if cob:
            corte = dt.datetime.fromisoformat(hist[0][0]) + dt.timedelta(days=1, hours=10, minutes=30)
            tocados = 0
            for fo in cob:
                f = db.collection("escuta_conversas").document(fo).get().to_dict() or {}
                ue = _sp(f.get("ultima_msg_equipe_em") or (f.get("ultima_msg_em") if f.get("ultima_msg_de") == "equipe" else None))
                if ue and ue >= corte:
                    tocados += 1
            T.append("• Execução comprovada: tocou %d de %d leads cobrados (%d%%)" % (tocados, len(cob), round(100 * tocados / len(cob))))
        er = Counter(x.get("erros") or {})
        if er:
            T.append("• Erros que mais se repetem: " + " · ".join("%s (%d)" % (CURTO[k], n) for k, n in er.most_common(3)))
        meta = max(1, round(x.get("parados", 0) * 0.2))
        T.append("• Compromisso sugerido: tirar %d leads de parado até amanhã" % meta)
        T.append("")
    rep = hoje.get("rep") or {}
    r3 = sum(1 for n in rep.values() if n >= 3)
    T.append("🔁 Erros repetidos 3 dias ou mais: %d" % r3)
    T.append("")
    T.append("_Na reunião: comece pelo erro nº 1 de cada uma, use 1 caso real do alinhamento das 10h30 como exemplo e feche com o compromisso do dia._")
    return "\n".join(T)

# ---------------------------------------------------------------- envio
def _fones():
    import cadencia as _c
    return {v: _c.FONES.get(v) for v in VENDEDORAS}

INICIO = os.environ.get("ALINHAMENTO_INICIO", "2026-11-30")      # combinado: primeiro envio automatico na segunda 30/11

def _antes_do_inicio():
    return _sp_now().date().isoformat() < INICIO

def enviar_alinhamento(d=None):
    import diario as _d
    if _sp_now().weekday() == 6 or (_antes_do_inicio() and not d):
        return {"ok": True, "pulado": "domingo ou antes do inicio"}
    r = gerar_alinhamento(d)
    fones = _fones()
    res = {}
    for v in VENDEDORAS:
        if not fones.get(v):
            res[v] = {"ok": False, "erro": "sem telefone"}; continue
        oks = [_d.enviar(t, fones[v]) for t in r["vendedoras"][v]]
        if _sp_now().date().isoformat() == MUTIRAO_INI:
            oks += [_d.enviar(t, fones[v]) for t in r["mutirao"][v]]
        res[v] = {"ok": all(o.get("ok") for o in oks), "erro": next((o.get("erro") for o in oks if not o.get("ok")), None), "partes": len(oks)}
    for v in VENDEDORAS:
        for t in r["gestao"][v]:
            _d.enviar(t)
    _fw._get_db().collection(COLL).document(r["dia"]).set({"envios": res}, merge=True)
    if not all(x.get("ok") for x in res.values()):
        falhas = ", ".join("%s (%s)" % (NOME_V[v], x.get("erro")) for v, x in res.items() if not x.get("ok"))
        _d.enviar("⚠️ Jarbas: o alinhamento NÃO chegou para: %s. Provável janela de 24h fechada: peça para ela mandar *ok* para o número da clínica." % falhas)
    return res

def reenviar_falhas():
    """14h: reenvia o alinhamento a quem nao recebeu as 10h30 (ex.: janela fechada na segunda; ela ja falou com a clinica)."""
    import diario as _d
    hoje_d = (_sp_now().date() - dt.timedelta(days=1)).isoformat()
    doc = _fw._get_db().collection(COLL).document(hoje_d).get().to_dict() or {}
    falhou = [v for v, x in (doc.get("envios") or {}).items() if not x.get("ok")]
    if not falhou:
        return {"ok": True, "nada": True}
    r = gerar_alinhamento(hoje_d, gravar=False)
    fones = _fones()
    res = dict(doc.get("envios") or {})
    for v in falhou:
        if fones.get(v):
            oks = [_d.enviar(t, fones[v]) for t in r["vendedoras"][v]]
            if _sp_now().date().isoformat() == MUTIRAO_INI:
                oks += [_d.enviar(t, fones[v]) for t in r["mutirao"][v]]
            res[v] = {"ok": all(o.get("ok") for o in oks), "erro": next((o.get("erro") for o in oks if not o.get("ok")), None), "reenvio": True}
    _fw._get_db().collection(COLL).document(hoje_d).set({"envios": res}, merge=True)
    return res

def enviar_resumao(d=None):
    import diario as _d
    if _sp_now().weekday() == 6 or (_antes_do_inicio() and not d):
        return {"ok": True, "pulado": "domingo"}
    return _d.enviar(resumao(d))

def lembrete_equipe():
    """18h30: pede ok a quem ainda nao falou com a clinica desde as 06h (a janela de 24h fecharia antes do alinhamento)."""
    import diario as _d
    db = _fw._get_db()
    agora = _sp_now()
    res = {}
    for v, fo in _fones().items():
        if not fo:
            continue
        f = db.collection("escuta_conversas").document(_d._norm(fo)).get().to_dict() or {}
        ul = _sp(f.get("ultima_msg_lead_em") or (f.get("ultima_msg_em") if f.get("ultima_msg_de") == "lead" else None) or f.get("ultima_msg_lead"))
        if ul and ul.date() == agora.date() and ul.hour >= 6:
            res[v] = {"ok": True, "lembrete": False}; continue
        r = _d.enviar("🔔 Jarbas: %s, responda *ok* aqui para o seu alinhamento de amanhã chegar (o WhatsApp só deixa a clínica te mandar mensagem se você falou com este número nas últimas 24h)." % NOME_V[v], fo)
        res[v] = {"ok": r.get("ok"), "lembrete": True, "erro": r.get("erro")}
    falhas = [NOME_V[v] for v, x in res.items() if x.get("lembrete") and not x.get("ok")]
    if falhas:
        _d.enviar("⚠️ Jarbas: a janela do WhatsApp de %s já fechou. Peça para mandar *ok* para o número da clínica, senão o alinhamento de amanhã não chega." % " e ".join(falhas))
    return res

def iniciar(sched):
    if sched is None or os.environ.get("ALINHAMENTO_ON", "1") == "0":
        return
    sched.add_job(enviar_alinhamento, "cron", hour=10, minute=30)
    sched.add_job(enviar_resumao, "cron", hour=12, minute=30)
    sched.add_job(reenviar_falhas, "cron", hour=14, minute=0)
    sched.add_job(lembrete_equipe, "cron", hour=18, minute=30)
    print("[alinhamento] agendado 10h30 (vendedoras) + 12h30 (resumao) + 14h (reenvio) + 18h30 (lembrete de janela)", flush=True)
