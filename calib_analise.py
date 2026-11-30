"""Calibracao semanal v4 (29/11, correcoes do Xandao).

- Erros medidos por fatos objetivos (horario e tipo das mensagens), nao por nota de IA:
  sem_retomada, cobertura, sem_convite. Preco dado quando a lead pede nao e erro.
- Cada caso e atribuido a vendedora dona da conversa (quem mais falou com a lead nos ultimos 30 dias).
- Toda analise que vai para aprovacao le a CONVERSA INTEIRA (do comeco ao fim), nunca trechos.
- Numeros e decisoes sao montados aqui, em Python; a IA so narra o caso real a partir da conversa completa.
"""
import datetime as dt
import re
from collections import Counter, defaultdict

import calibracao as _c

_AUDIO = ("audio", "ptt", "voice")
_HORA = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3])(?::[0-5]\d|h[0-5]\d|h)(?![0-9])", re.I)
_FECHOU = ("comprovante", "dados para a entrada", "dados para entrada", "chave pix", "link de pagamento", "link para pagamento")
_INI_HIST = dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc)

DECISAO = {
    "sem_proximo_passo": ("Lead pronta para decidir ficou sem convite",
                          "não receberam o convite para a Avaliação com 2 horários",
                          "quando a lead chegar ao ponto de decisão, propor a Avaliação com 2 horários na mesma mensagem "
                          "(ou o fechamento, se houver condição com prazo real)."),
    "retomada_fraca": ("Lead esfriou no ponto de decisão e a retomada foi fraca",
                       "esfriaram e a retomada veio sem horários, sem ligação e sem áudio",
                       "retomar no mesmo dia e, no dia seguinte, ligar ou mandar áudio, já com 2 horários."),
}
ERRO_TXT = {"sem_proximo_passo": "Pronta para decidir e sem convite com 2 horários",
            "retomada_fraca": "Esfriou no ponto de decisão e a retomada foi fraca"}

_SCH_J = {"type": "object", "properties": {
    "chegou_ponto_decisao": {"type": "boolean"},
    "ponto_quando": {"type": "string", "description": "dia e horario da conversa em que a lead chegou ao ponto"},
    "ponto_frase_lead": {"type": "string", "description": "a frase da lead que mostra o ponto (curta)"},
    "propos_proximo_passo": {"type": "boolean"},
    "esfriou_depois": {"type": "boolean"},
    "retomada": {"type": "string", "enum": ["nao_se_aplica", "boa", "fraca", "nenhuma"]},
    "erro": {"type": "string", "enum": ["nenhum", "sem_proximo_passo", "retomada_fraca"]},
    "erro_na_semana": {"type": "boolean", "description": "o momento da falha aconteceu dentro do periodo informado"},
    "atendeu": {"type": "string", "enum": ["julia", "isadora", "outra", "nao_identificado"],
                "description": "quem da equipe conduziu a conversa no momento da falha (pela assinatura, apresentacao ou nome nas mensagens)"},
    "o_que_aconteceu": {"type": "string"}},
    "required": ["chegou_ponto_decisao", "propos_proximo_passo", "esfriou_depois", "retomada", "erro", "erro_na_semana", "o_que_aconteceu"]}

_SYS_J = ("Voce e um gerente comercial experiente do Instituto Dayane Mafra (pos-operatorio e estetica, Barueri). "
          "Leia a conversa de WhatsApp INTEIRA, do comeco ao fim, e julgue como um vendedor julgaria. "
          "PONTO DE DECISAO: a lead ja foi aquecida e qualificada e mostra que esta decidindo: perguntou valor, forma de "
          "pagamento ou parcelamento; disse que gostou, que quer fazer ou que e isso que procura; perguntou de agenda ou "
          "disponibilidade; ou reagiu bem a uma condicao/oferta. Lead em qualificacao ou aquecimento NAO esta no ponto, "
          "mesmo que tenha respondido varias perguntas. "
          "ERROS (so existem se a lead chegou ao ponto): 'sem_proximo_passo' = depois do ponto, a vendedora nao propos o "
          "proximo passo (Avaliacao presencial ou online com 2 horarios, ou fechamento quando ha condicao com prazo real). "
          "'retomada_fraca' = depois do ponto a lead esfriou e a retomada nao veio no mesmo dia, ou no dia seguinte veio sem "
          "ligacao, sem audio e sem horarios (mensagem longa nao conta). Ligacoes nao aparecem na conversa: se houver sinal "
          "de ligacao (ex.: 'te liguei', 'tentei te ligar'), conte como ligacao. Se as duas falhas existirem, escolha a que "
          "fez a negociacao travar. Dar preco quando a lead pede e correto. Agendou, comprou ou fechou = 'nenhum'. "
          "'o_que_aconteceu': no maximo 2 frases simples, contando a negociacao como ela foi e onde travou, com dia da semana "
          "e horario da conversa. 'atendeu': quem da equipe conduzia a conversa no momento da falha (veja nomes nas linhas, "
          "apresentacoes como 'sou a Isadora' e assinaturas); se nao der para saber, 'nao_identificado'. Nunca invente. Portugues do Brasil, sem travessao. Responda usando a ferramenta 'julgamento'.")

def julgar(cli, modelo, nome, conversa, ini_d, fim_d):
    import json as _json
    msg = cli.messages.create(model=modelo, max_tokens=6000, system=_SYS_J,
                              tools=[{"name": "julgamento", "description": "Registra o julgamento.", "input_schema": _SCH_J}],
                              tool_choice={"type": "auto"},
                              messages=[{"role": "user", "content": "Periodo analisado: %s a %s.\nLead: %s\n\nCONVERSA COMPLETA:\n%s"
                                         % (ini_d.strftime("%d/%m"), fim_d.strftime("%d/%m"), nome, conversa)}])
    out = {}
    for b_ in msg.content:
        if getattr(b_, "type", None) == "tool_use":
            out = dict(b_.input)
    if not out:
        import jarbas as _jb
        out = _jb._parse_json("".join(getattr(b_, "text", "") or "" for b_ in msg.content)) or {}
    return out, getattr(msg, "usage", None)

_DIA = ("seg", "ter", "qua", "qui", "sex", "sáb", "dom")

def quando(t):
    x = _c._sp(t)
    return "%s %s" % (_DIA[x.weekday()], x.strftime("%d/%m %H:%M"))

def _d(t):
    return _c._sp(t).date()

def _prox_util(d):
    d = d + dt.timedelta(days=1)
    return d + dt.timedelta(days=1) if d.weekday() == 6 else d

def _fim_dia_utc(d):
    return dt.datetime.combine(d + dt.timedelta(days=1), dt.time(3, 0), tzinfo=dt.timezone.utc)

def _eh_audio(m):
    t = (m.get("tipo") or "").lower()
    return t in _AUDIO or "call" in t

def tem_convite(t):
    return "avalia" in _c._norm_txt(t) and len(set(x.lower() for x in _HORA.findall(t or ""))) >= 2

def msgs(fone):
    return [m for m in _c._msgs_fone(fone, _INI_HIST) if m.get("de") in ("lead", "equipe")]

def dono(ms, agora):
    cnt = Counter(_c._vkey(m.get("remetente")) for m in ms
                  if m.get("de") == "equipe" and m["_t"] > agora - dt.timedelta(days=30))
    cnt.pop(None, None)
    return cnt.most_common(1)[0][0] if cnt else None

def _bloco_fim(eq_apos):
    """Fim do bloco de resposta da equipe (mensagens encadeadas com ate 30 min entre si)."""
    t = eq_apos[0]["_t"]
    for m in eq_apos[1:]:
        if (m["_t"] - t).total_seconds() > 1800:
            break
        t = m["_t"]
    return t

def diagnostico(ms, rank, ini_d, fim_d, agora):
    """Fatos objetivos de um lead na semana. rank = estagio no CE (>=3 agendou ou ganhou: nao avalia)."""
    out = {}
    lead = [m for m in ms if m["de"] == "lead"]
    eq = [m for m in ms if m["de"] == "equipe"]
    if not lead or not eq or rank >= 3:
        return out
    # sem convite: respondeu a qualificacao (2+ mensagens depois da 1a da equipe) e nunca recebeu Avaliacao com 2 horarios
    lead_pos = [m for m in lead if m["_t"] > eq[0]["_t"]]
    if len(lead_pos) >= 2 and ini_d <= _d(lead[-1]["_t"]) <= fim_d:
        tx = [m.get("texto") or "" for m in eq]
        fechou = any(k in _c._norm_txt(t) for t in tx for k in _FECHOU)
        if not fechou and not any(tem_convite(t) for t in tx):
            out["sem_convite"] = {"em": _c._iso(lead[-1]["_t"])}
    # sem retomada: lead quente (3+ mensagens) parou de responder depois de uma resposta da equipe
    if len(lead) >= 3:
        tl = lead[-1]["_t"]
        apos = [m for m in eq if m["_t"] > tl]
        if apos:
            t1 = _bloco_fim(apos)
            d0 = _d(t1)
            d1 = _prox_util(d0)
            if ini_d <= d0 <= fim_d and agora >= _fim_dia_utc(d1):
                resto = [m for m in apos if m["_t"] > t1]
                mesmo = [m for m in resto if _d(m["_t"]) == d0 and (m["_t"] - t1).total_seconds() >= 3600]
                precisa = _c._sp(t1).hour < 18
                dia1 = [m for m in resto if _d(m["_t"]) == d1]
                if (precisa and not mesmo) or not any(_eh_audio(m) for m in dia1):
                    out["sem_retomada"] = {"parou_em": _c._iso(t1), "dia_seguinte": d1.isoformat(),
                                           "tentativas_mesmo_dia": len(mesmo), "tentativas_dia_seguinte": len(dia1),
                                           "audio_dia_seguinte": any(_eh_audio(m) for m in dia1)}
    return out

def atividade(convs):
    """(vendedora, dia) -> mensagens enviadas, somando todas as conversas lidas."""
    a = Counter()
    for ms in convs.values():
        for m in ms:
            if m["de"] == "equipe":
                v = _c._vkey(m.get("remetente"))
                if v:
                    a[(v, _d(m["_t"]))] += 1
    return a

def aplicar_cobertura(diag, donos, ativ):
    """Se no dia seguinte a dona nao trabalhou e a outra trabalhou, o erro vira de cobertura."""
    for f, dg in diag.items():
        r = dg.get("sem_retomada")
        dn = donos.get(f)
        if not r or not dn or r["tentativas_dia_seguinte"]:
            continue
        d1 = dt.date.fromisoformat(r["dia_seguinte"])
        outras = [v for v in _c.VENDEDORAS if v != dn and ativ.get((v, d1))]
        if not ativ.get((dn, d1)) and outras:
            dg["cobertura"] = dict(r, ausente=dn, presente=outras[0])
            dg.pop("sem_retomada")

def conversa_txt(ms, lim=14000):
    """Conversa INTEIRA em texto. Se passar do limite, corta do comeco (o fim da negociacao nunca e cortado)."""
    L = []
    for m in ms:
        t = (m.get("texto") or "").strip()
        if not t and (m.get("transcricao") or "").strip():
            t = "[áudio] " + m["transcricao"].strip()
        if not t:
            t = "[%s]" % (m.get("tipo") or "mídia")
        quem = "Lead" if m["de"] == "lead" else (_c.NOME_V.get(_c._vkey(m.get("remetente")), "Equipe"))
        L.append("%s %s: %s" % (quando(m["_t"]), quem, t[:900]))
    s = "\n".join(L)
    if len(s) > lim:
        s = "[início da conversa omitido por tamanho]\n" + s[-lim:]
    return s

def candidato(ms, rank, ini_d, fim_d):
    """Pre-filtro barato: lead com conversa de verdade (3+ mensagens), ainda sem agendar/comprar, ativa no periodo."""
    if rank >= 3:
        return False
    lead = [m for m in ms if m["de"] == "lead"]
    if len(lead) < 3:
        return False
    return any(ini_d <= _d(m["_t"]) <= fim_d for m in ms)

import os as _os
_SELLERS = {}
for _p in _os.environ.get("SELLERS_MAP", "96854:Julia Ignácio,103957:Isadora Rodrigues Santos,96191:Sem dona (fila)").split(","):
    if ":" in _p:
        _k, _v = _p.split(":", 1)
        _SELLERS[_k.strip()] = _v.strip()

def dono_crm(lead_doc, fone=None):
    """Dona do lead no CRM do CE (seller_id da oportunidade mais recente; a outra frente mapeou os ids em 29/11)."""
    if fone:
        try:
            ops = [d.to_dict() or {} for d in _c._db().collection(_os.environ.get("ESCUTA_CRM_COLL", "escuta_crm"))
                   .where("fone", "==", fone).limit(10).stream()]
            ops.sort(key=lambda o: str(o.get("atualizado_em_ce") or ""), reverse=True)
            for o in ops:
                raw = o.get("raw") or {}
                if isinstance(raw, str):
                    try:
                        import json as _j
                        raw = _j.loads(raw)
                    except Exception:
                        raw = {}
                sid = str(o.get("seller_id") or raw.get("seller_id") or "")
                nome = _SELLERS.get(sid) or o.get("vendedor")
                v = _c._vkey(nome)
                if v:
                    return v
        except Exception:
            pass
    return _c._vkey((lead_doc.get("crm") or {}).get("vendedor") or (lead_doc.get("conduta") or {}).get("atendente"))

def erros_semana(fones, leads, sit_de, ini_d, fim_d, agora, valor_de, cli=None, modelo=None, custo=None):
    """Le a conversa inteira de cada candidato e pede o julgamento de um gerente comercial (IA). So conta o confirmado."""
    from concurrent.futures import ThreadPoolExecutor
    convs, donos, cands = {}, {}, []
    for f in fones:
        if f not in leads:
            continue
        ms = msgs(f)
        if not ms:
            continue
        convs[f] = ms
        donos[f] = dono_crm(leads[f], f) or dono(ms, agora)
        if candidato(ms, _c._rank(sit_de(f)[1]), ini_d, fim_d):
            cands.append(f)
    jul = {}
    def _um(f):
        try:
            return f, julgar(cli, modelo, (leads.get(f) or {}).get("nome") or "lead", conversa_txt(convs[f], 20000), ini_d, fim_d)
        except Exception as e:
            return f, ({"_erro": repr(e)[:120]}, None)
    with ThreadPoolExecutor(max_workers=6) as ex:
        for f, (j, u) in ex.map(_um, cands):
            jul[f] = j
            if custo is not None and u is not None:
                custo.append(u)
    E, casos = {}, defaultdict(list)
    den = sum(1 for j in jul.values() if j.get("chegou_ponto_decisao"))
    for f, j in jul.items():
        k = j.get("erro")
        if not j.get("chegou_ponto_decisao") or k not in DECISAO or not j.get("erro_na_semana"):
            continue
        e = E.setdefault(k, {"k": k, "txt": ERRO_TXT[k], "leads": 0, "perdidos": 0, "valor": 0, "por_v": Counter(), "den": den})
        e["leads"] += 1
        e["por_v"][donos.get(f) or "sem_dona"] += 1
        if sit_de(f)[0] == "perdido":
            e["perdidos"] += 1
            e["valor"] += valor_de(f)
        casos[k].append({"fone": f, "nome": (leads.get(f) or {}).get("nome") or "lead sem nome", "vendedora": donos.get(f),
                         "responsavel": donos.get(f), "fatos": {kk: j.get(kk) for kk in ("ponto_quando", "ponto_frase_lead", "retomada")},
                         "atendeu": j.get("atendeu") if j.get("atendeu") in _c.VENDEDORAS else None,
                         "o_que_aconteceu": j.get("o_que_aconteceu"), "ult": max(m["_t"] for m in convs[f])})
    for k in casos:
        casos[k].sort(key=lambda c: c["ult"], reverse=True)
    erros = sorted(({**e, "por_v": dict(e["por_v"])} for e in E.values()), key=lambda x: -x["leads"])
    resumo_j = {"candidatos": len(cands), "chegaram_ao_ponto": den, "falhas_julgamento": sum(1 for j in jul.values() if j.get("_erro"))}
    return erros, casos, convs, donos, resumo_j

def exemplos(casos, por_erro=1):
    return {k: cs[:por_erro] for k, cs in casos.items()}
