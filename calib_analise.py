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
    "sem_retomada": ("Lead quente que parou de responder",
                     "nova tentativa no mesmo dia e, no dia seguinte, ligação e áudio. Mensagem longa não conta como retomada."),
    "cobertura": ("Folga de uma vendedora",
                  "a outra assume no dia os leads quentes dela."),
    "sem_convite": ("Lead que respondeu à qualificação",
                    "convite para a Avaliação com 2 horários na mesma mensagem."),
}
ERRO_TXT = {"sem_retomada": "Lead esfriou e ficou sem retomada", "cobertura": "Lead quente sem ninguém na folga da vendedora",
            "sem_convite": "Lead respondeu e não recebeu convite com 2 horários"}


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

def erros_semana(fones, leads, sit_de, ini_d, fim_d, agora, valor_de):
    """Le a conversa inteira de cada lead e devolve (erros agregados, casos por erro, convs, donos)."""
    convs, donos, diag = {}, {}, {}
    for f in fones:
        if f not in leads:
            continue
        ms = msgs(f)
        if not ms:
            continue
        convs[f] = ms
        donos[f] = dono(ms, agora)
        sit, est = sit_de(f)
        diag[f] = diagnostico(ms, _c._rank(est), ini_d, fim_d, agora)
    aplicar_cobertura(diag, donos, atividade(convs))
    E = {}
    casos = defaultdict(list)
    for f, dg in diag.items():
        for k, det in dg.items():
            e = E.setdefault(k, {"k": k, "txt": ERRO_TXT[k], "leads": 0, "perdidos": 0, "valor": 0, "por_v": Counter()})
            e["leads"] += 1
            resp = det.get("presente") if k == "cobertura" else donos.get(f)
            e["por_v"][resp or "outro"] += 1
            if sit_de(f)[0] == "perdido":
                e["perdidos"] += 1
                e["valor"] += valor_de(f)
            ult = max(m["_t"] for m in convs[f])
            casos[k].append({"fone": f, "nome": (leads.get(f) or {}).get("nome") or "lead sem nome",
                             "vendedora": donos.get(f), "responsavel": resp, "fatos": det, "ult": ult})
    for k in casos:
        casos[k].sort(key=lambda c: c["ult"], reverse=True)
    erros = sorted(({**e, "por_v": dict(e["por_v"])} for e in E.values()), key=lambda x: -x["leads"])
    return erros, casos, convs, donos

def exemplos(casos, por_erro=2):
    """Ate 2 exemplos por erro, de vendedoras diferentes quando possivel."""
    out = {}
    for k, cs in casos.items():
        esc, vs = [], set()
        for c in cs:
            if len(esc) >= por_erro:
                break
            if c["responsavel"] not in vs:
                esc.append(c); vs.add(c["responsavel"])
        for c in cs:
            if len(esc) >= por_erro:
                break
            if c not in esc:
                esc.append(c)
        out[k] = esc
    return out
