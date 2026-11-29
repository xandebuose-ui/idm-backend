# -*- coding: utf-8 -*-
"""
IDM - MONITOR DO FORMULARIO DO SITE (27/11/2026, aprovado pelo Xandao).
Planilha "LEADS | Site Institucional" (publica, lida pelo link em CSV) a cada 1 min, das 06h as 23h59
(madrugada pausada, como o resto do IDM). Cada envio e cruzado com as conversas gravadas pelo coletor
(escuta_conversas/{fone}). Regua de 5 min:
  - "nao chamou": envio sem mensagem do lead em 5 min;
  - "sem resposta": o lead chamou e a equipe nao respondeu em 5 min.
Das 9h as 20h (seg a sab) o aviso e de FALHA. Fora disso o aviso e INFORMATIVO, e a falha so conta
a partir das 9h (aviso as 9h05 se continuar igual). Avisos vao so para o Xandao (diario.enviar).
Sem IA: regra e relogio, zero token. Nada e rotulado por falha de cruzamento: sem leitura das conversas
o monitor nao conclui nada. Estado em escuta_site_leads/{chave}; controle em escuta_site_meta/estado.
Lembrete unico: terca 01/12/2026 14h, se nao tiver chegado lead real, lembrar o Xandao de cobrar os testes.
"""
import os, csv, io, re, hashlib, unicodedata, datetime as dt
import urllib.request as _ur

import firebase_writer as _fw

SHEET_ID = os.environ.get("SITE_SHEET_ID", "17LheIAIz3MktYKznfhm6GHgeqpvk4Zqvq140a0QJsPA")
URL = "https://docs.google.com/spreadsheets/d/%s/export?format=csv" % SHEET_ID
LIGADO = os.environ.get("MONITOR_SITE_ON", "0") == "1"   # 29/11: PAUSADO a pedido do Xandao ate resolver com o marketing (planilha parece ser da LP da mentoria)
COLL, META = "escuta_site_leads", "escuta_site_meta"
REGUA = dt.timedelta(minutes=5)
FRASE = "vim pelo site"
LEMBRETE_EM = dt.datetime(2026, 12, 1, 17, 0, tzinfo=dt.timezone.utc)   # 01/12 14h00 em Brasilia
UTC = dt.timezone.utc
ST = {"ligado": LIGADO, "ultima": None, "ok": None, "erro": None, "linhas": 0, "abertos": 0,
      "avisos_enviados": 0, "avisos_falharam": 0, "colunas": None, "lembrete_terca": None}

def _agora():
    return dt.datetime.now(UTC)

def _sp(t):
    return t - dt.timedelta(hours=3)

def _iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

def _parse_iso(s):
    try:
        return dt.datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    except Exception:
        return None

def _sem_acento(s):
    return "".join(c for c in unicodedata.normalize("NFD", (s or "").lower()) if unicodedata.category(c) != "Mn")

def _fone10(raw):
    d = re.sub(r"\D", "", raw or "")
    if len(d) >= 12 and d.startswith("55"):
        d = d[2:]
    if len(d) not in (10, 11):
        return None
    return d[:2] + d[-8:]

def _fone_bonito(raw):
    d = re.sub(r"\D", "", raw or "")
    if len(d) >= 12 and d.startswith("55"):
        d = d[2:]
    if len(d) == 11:
        return "(%s) %s-%s" % (d[:2], d[2:7], d[7:])
    if len(d) == 10:
        return "(%s) %s-%s" % (d[:2], d[2:6], d[6:])
    return raw or "sem telefone"

def _data_envio(v):
    """Data/hora da planilha (horario de Brasilia se vier sem fuso) -> UTC."""
    v = (v or "").strip()
    if not v:
        return None
    for f in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y, %H:%M:%S", "%d/%m/%Y, %H:%M",
              "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y %H:%M:%S"):
        try:
            return dt.datetime.strptime(v[:19], f) .replace(tzinfo=UTC) + dt.timedelta(hours=3)
        except Exception:
            pass
    try:
        t = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        return t.astimezone(UTC) if t.tzinfo else t.replace(tzinfo=UTC) + dt.timedelta(hours=3)
    except Exception:
        return None

def _colunas(cab):
    """Acha as colunas pelo nome, sem depender da ordem."""
    m = {}
    for i, c in enumerate(cab):
        k = _sem_acento(c)
        if "nome" in k and "nome" not in m:
            m["nome"] = i
        elif any(x in k for x in ("telefone", "whats", "celular", "fone")) and "fone" not in m:
            m["fone"] = i
        elif "mail" in k and "email" not in m:
            m["email"] = i
        elif any(x in k for x in ("data", "hora", "carimbo", "timestamp", "enviado", "submitted", "date")) and "data" not in m:
            m["data"] = i
        elif any(x in k for x in ("servico", "interesse", "procedimento", "tratamento")) and "servico" not in m:
            m["servico"] = i
        elif any(x in k for x in ("mensagem", "message", "duvida", "comentario", "observ")) and "msg" not in m:
            m["msg"] = i
    return m

def _ler_planilha():
    rq = _ur.Request(URL, headers={"User-Agent": "Mozilla/5.0 IDM"})
    with _ur.urlopen(rq, timeout=30) as r:
        txt = r.read().decode("utf-8-sig", "ignore")
    if txt.lstrip().startswith("<"):
        raise RuntimeError("planilha nao devolveu CSV (acesso pelo link fechado?)")
    linhas = [l for l in csv.reader(io.StringIO(txt)) if any((c or "").strip() for c in l)]
    return linhas

def _horario_comercial(t):
    s = _sp(t)
    return s.weekday() != 6 and 9 <= s.hour < 20

def _proxima_abertura(t):
    s = _sp(t)
    d = s.replace(hour=9, minute=0, second=0, microsecond=0)
    if s >= d.replace(hour=20):
        d = d + dt.timedelta(days=1)
    while d.weekday() == 6:
        d = d + dt.timedelta(days=1)
    return d + dt.timedelta(hours=3)   # volta para UTC

def _hora_da_falha(evento):
    """Quando o atraso vira FALHA: 5 min depois do evento se cair no horario; senao 9h05 do proximo dia util."""
    alvo = evento + REGUA
    if _horario_comercial(alvo):
        return alvo
    return _proxima_abertura(alvo) + REGUA

def _msgs(db, f10, desde):
    ref = db.collection("escuta_conversas").document(f10)
    out = []
    meses = {_sp(desde).strftime("%Y-%m"), _sp(_agora()).strftime("%Y-%m"),
             desde.strftime("%Y-%m"), _agora().strftime("%Y-%m")}
    for mes in meses:
        for m in ref.collection("msgs_" + mes).where("data", ">=", _iso(desde - dt.timedelta(minutes=10))).stream():
            d = m.to_dict() or {}
            t = _parse_iso(d.get("data"))
            if t:
                out.append((t, d.get("de"), d.get("sender_type"), d.get("texto") or ""))
    return sorted(out)

def _conversa(db, f10, desde):
    """(chamou_em, respondido_em) olhando as mensagens gravadas pelo coletor."""
    fic = db.collection("escuta_conversas").document(f10).get()
    if not fic.exists:
        return None, None
    ult = _parse_iso((fic.to_dict() or {}).get("ultima_msg_em"))
    if ult and ult < desde - dt.timedelta(minutes=10):
        return None, None
    chamou = resp = None
    for t, de, stp, _txt in _msgs(db, f10, desde):
        if de == "lead" and chamou is None:
            chamou = t
        elif chamou and de == "equipe" and stp == "users" and t >= chamou:
            resp = t
            break
    return chamou, resp

def _por_frase(db, desde, nome):
    """Plano B (telefone digitado diferente): conversa nova com a frase do site e o mesmo primeiro nome."""
    pn = _sem_acento((nome or "").split(" ")[0]) if nome else ""
    q = db.collection("escuta_conversas").where("primeira_chegada", ">=", _iso(desde - dt.timedelta(minutes=10))).limit(30)
    for doc in q.stream():
        for t, de, _s, txt in _msgs(db, doc.id, desde)[:3]:
            tx = _sem_acento(txt)
            if de == "lead" and FRASE in tx and (not pn or pn in tx or pn in _sem_acento((doc.to_dict() or {}).get("nome") or "")):
                return doc.id
    return None

def _enviar(texto):
    import diario as _d
    try:
        r = _d.enviar(texto)
    except Exception as e:
        r = {"ok": False, "erro": repr(e)[:160]}
    if r.get("ok"):
        ST["avisos_enviados"] += 1
    else:
        ST["avisos_falharam"] += 1
        ST["erro"] = "aviso no WhatsApp falhou: %s" % (r.get("erro") or "")[:120]
    return bool(r.get("ok"))

def _linha_lead(x):
    s = "*%s · %s*" % (x.get("nome") or "Sem nome", _fone_bonito(x.get("fone_raw")))
    s += "\nEnviou o formulário às %s" % _sp(_parse_iso(x["enviado_em"])).strftime("%Hh%M de %d/%m")
    if x.get("servico"):
        s += "\nInteresse: %s" % x["servico"][:80]
    if x.get("repetido_de"):
        s += "\nJá tinha enviado em %s" % x["repetido_de"]
    return s

def _avisar(db, ref, x, tipo, falha):
    chave = "%s_%s" % (tipo, "falha" if falha else "info")
    if chave in (x.get("avisos") or []) or ("%s_falha" % tipo) in (x.get("avisos") or []):
        return   # ja avisou isso (falha vale mais que informativo)
    teste = "[TESTE] " if x.get("teste") else ""
    if tipo == "nao_chamou":
        tit = "Site: lead preencheu o formulário e não chamou no WhatsApp em 5 min"
        acao = "A equipe precisa ligar para ele." if falha else "Fora do horário de atendimento. Se a equipe não ligar, aviso de novo às 9h05."
    else:
        tit = "Site: lead chamou no WhatsApp e ninguém respondeu em 5 min"
        acao = "Ninguém respondeu ainda." if falha else "Fora do horário de atendimento. Se continuar sem resposta, aviso de novo às 9h05."
    icone = "🚨" if falha else "🔔"
    if _enviar("%s %s%s\n\n%s\n\n%s" % (icone, teste, tit, _linha_lead(x), acao)):
        ref.set({"avisos": (x.get("avisos") or []) + [chave]}, merge=True)
        x["avisos"] = (x.get("avisos") or []) + [chave]

def _lembrete_terca(db, agora, reais):
    meta = db.collection(META).document("estado")
    m = (meta.get().to_dict() or {}) if meta.get().exists else {}
    if m.get("lembrete_terca") or agora < LEMBRETE_EM:
        ST["lembrete_terca"] = m.get("lembrete_terca") or "agendado para 01/12 14h"
        return
    if reais:
        meta.set({"lembrete_terca": "dispensado: chegou lead real (%d)" % reais}, merge=True)
        return
    if _enviar("🔔 Lembrete: o marketing ficou de terminar os ajustes do formulário do site hoje até o almoço, "
               "e até agora não chegou nenhum lead real pela planilha. Vale cobrar os envios de teste."):
        meta.set({"lembrete_terca": "enviado em " + _iso(agora)}, merge=True)

def rodar(motivo="poll"):
    if not LIGADO:
        return {"ok": True, "skip": "desligado"}
    agora = _agora()
    if _sp(agora).hour < 6 and motivo == "poll":
        return {"ok": True, "skip": "pausa 00h-06h"}
    db = _fw._get_db()
    if not db:
        ST["erro"] = "sem banco"
        return {"ok": False}
    ST["ultima"] = _iso(agora)
    try:
        linhas = _ler_planilha()
    except Exception as e:
        ST["ok"], ST["erro"] = False, "leitura da planilha: %s" % repr(e)[:140]
        return {"ok": False}
    ST["ok"], ST["erro"] = True, None
    if not linhas:
        ST["linhas"], ST["colunas"] = 0, "planilha vazia"
        _lembrete_terca(db, agora, 0)
        return {"ok": True, "linhas": 0}
    cab, dados = linhas[0], linhas[1:]
    col = _colunas(cab)
    ST["colunas"], ST["linhas"] = {k: cab[v] for k, v in col.items()}, len(dados)
    if "fone" not in col:
        ST["erro"] = "não achei a coluna de telefone no cabeçalho"
        return {"ok": False}
    existentes = {d.id: d.to_dict() or {} for d in db.collection(COLL).stream()}
    vistos_fone, abertos, reais = {}, 0, 0
    for x in sorted(existentes.values(), key=lambda v: v.get("enviado_em") or ""):
        if x.get("fone10") and not x.get("teste"):
            vistos_fone.setdefault(x["fone10"], x.get("enviado_em"))
    for row in dados:
        g = lambda k: (row[col[k]].strip() if k in col and col[k] < len(row) else "")
        chave = hashlib.sha1("|".join(row).encode("utf-8")).hexdigest()[:20]
        ref = db.collection(COLL).document(chave)
        x = existentes.get(chave)
        if x is None:
            env = _data_envio(g("data")) or agora
            nome = g("nome")
            f10 = _fone10(g("fone"))
            x = {"nome": nome, "fone_raw": g("fone"), "fone10": f10, "email": g("email"), "servico": g("servico"),
                 "msg": g("msg")[:500], "enviado_em": _iso(env), "visto_em": _iso(agora), "avisos": [],
                 "teste": "teste" in _sem_acento(nome), "spam": f10 is None,
                 "historico": (agora - env) > dt.timedelta(minutes=60),
                 "status": "aguardando"}
            if f10 and f10 in vistos_fone:
                x["repetido_de"] = _sp(_parse_iso(vistos_fone[f10]) or agora).strftime("%d/%m %Hh%M")
            ref.set(x)
            if f10 and not x["teste"]:
                vistos_fone.setdefault(f10, x["enviado_em"])
        if not x.get("teste") and not x.get("spam"):
            reais += 1
        if x.get("historico") or x.get("spam") or x.get("status") in ("atendido",):
            continue
        env = _parse_iso(x["enviado_em"])
        f10 = x.get("fone10")
        chamou = _parse_iso(x.get("chamou_em"))
        resp = None
        try:
            if f10:
                c, r = _conversa(db, f10, env)
                chamou = chamou or c
                resp = r
            if not chamou and agora >= env + REGUA:
                alt = _por_frase(db, env, x.get("nome"))
                if alt:
                    c, r = _conversa(db, alt, env)
                    chamou, resp = c, r
                    ref.set({"fone10_conversa": alt}, merge=True)
        except Exception as e:
            ST["erro"] = "leitura das conversas: %s" % repr(e)[:120]
            abertos += 1
            continue   # sem leitura das conversas, nao conclui nada
        if resp:
            ref.set({"status": "atendido", "chamou_em": _iso(chamou), "respondido_em": _iso(resp)}, merge=True)
            continue
        abertos += 1
        if chamou:
            if not x.get("chamou_em"):
                ref.set({"status": "chamou", "chamou_em": _iso(chamou)}, merge=True)
            marco, tipo = chamou, "sem_resposta"
        else:
            marco, tipo = env, "nao_chamou"
        if agora < marco + REGUA:
            continue
        falha = agora >= _hora_da_falha(marco) and _horario_comercial(agora)
        if falha:
            _avisar(db, ref, x, tipo, True)
        else:
            _avisar(db, ref, x, tipo, False)
    ST["abertos"] = abertos
    _lembrete_terca(db, agora, reais)
    return {"ok": True, "linhas": len(dados), "abertos": abertos}

def saude():
    return dict(ST)

def iniciar(sched):
    if sched is None:
        return
    import coletor as _col
    try:
        _col.registrar_extra("monitor_site", saude)
    except Exception:
        pass
    sched.add_job(rodar, "interval", minutes=1, max_instances=1, coalesce=True)
    print("[monitor_site] ligado (1 min, 06h-23h59)", flush=True)
