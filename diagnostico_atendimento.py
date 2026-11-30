# -*- coding: utf-8 -*-
"""
IDM - Passo 5: Diagnostico do Atendimento (preparado em 06/11/2026, ainda nao publicado).

So LEITURA do que o coletor ja gravou (escuta_conversas + escuta_leads). Nao chama CliniChat nem CE.
Grava a leitura por lead em escuta_diagnostico/{fone} (admin only, dado de saude, sem copia de mensagem inteira).

Rotas (master ou segredo do Render):
  GET  /admin/diagnostico/midia    contagem de audio/video/imagem por mes, por lado (lead/equipe) e % ja transcrito
  POST /admin/diagnostico/rodar    le as conversas de lead do periodo com o modelo (retomavel: pula o que ja foi lido)
  GET  /admin/diagnostico/status   progresso da rodada
  GET  /admin/diagnostico/export   linhas anonimas (sem nome/telefone) para a analise e o documento

Retomavel de proposito: um deploy de outra frente reinicia o Render no meio; rodar de novo continua de onde parou.
"""
import os, time, json, hashlib, threading, datetime as dt
from collections import Counter

from fastapi import APIRouter, Header, HTTPException

import firebase_writer as _fw

COLL_CONV = os.environ.get("COLETOR_COLL_CONV", "escuta_conversas")
COLL_LEADS = os.environ.get("ENRIQ_COLL", "escuta_leads")
COLL_DIAG = "escuta_diagnostico"
MODEL = os.environ.get("DIAG_MODEL") or os.environ.get("JARBAS_MODEL", "claude-sonnet-5-5")
VERSAO = "d2"   # 30/11: regras aprovadas (ponto de decisao, preco em faixa, retomada fraca, conversa inteira)
MAX_MSGS = 400          # conversa de lead raramente passa disso; acima, fica o inicio (abordagem) + o fim (desfecho)
MAX_CHARS = 60000

ST = {"rodando": False, "inicio": None, "fim": None, "universo": 0, "feitas": 0, "puladas": 0,
      "erros": 0, "ultimo_erro": None, "custo_tokens": {"in": 0, "out": 0}}

_admin_ok = None   # injetado pelo main.py (mesma regra das outras rotas /admin)


def _db():
    return _fw._get_db()

def _p(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None

def _sp(d):
    return d - dt.timedelta(hours=3) if d else None

def _anon(fk):
    salt = os.environ.get("FONE_SALT", "idm")
    return hashlib.sha256((salt + "|" + str(fk)).encode()).hexdigest()[:10]


# --------------------------------------------------------------------------- mensagens
def _msgs(fk):
    ref = _db().collection(COLL_CONV).document(fk)
    out = []
    for sub in ref.collections():
        if not sub.id.startswith("msgs_"):
            continue
        for d in sub.stream():
            m = d.to_dict() or {}
            m["_dt"] = _p(m.get("data"))
            if m["_dt"]:
                out.append(m)
    out.sort(key=lambda m: m["_dt"])
    return out

_MARCA = {"audio": "[audio sem transcricao]", "ptt": "[audio sem transcricao]", "voice": "[audio sem transcricao]",
          "image": "[imagem]", "photo": "[imagem]", "video": "[video]", "document": "[arquivo]", "file": "[arquivo]",
          "sticker": "[figurinha]"}

def _linha(m):
    t = (m.get("texto") or "").strip()
    if not t and (m.get("transcricao") or "").strip():
        t = "[audio transcrito] " + m["transcricao"].strip()
    if not t and m.get("midia"):
        t = _MARCA.get((m.get("tipo") or "").lower(), "[%s]" % (m.get("tipo") or "midia"))
    if not t:
        return None
    quem = "LEAD" if m.get("de") == "lead" else "ATENDENTE"
    return "[%s] %s: %s" % (_sp(m["_dt"]).strftime("%d/%m %H:%M"), quem, t[:1500])

def _transcript(ms):
    ls = [x for x in (_linha(m) for m in ms if m.get("de") in ("lead", "equipe")) if x]
    if len(ls) > MAX_MSGS:
        ls = ls[:60] + ["[... %d mensagens omitidas ...]" % (len(ls) - MAX_MSGS)] + ls[-(MAX_MSGS - 60):]
    txt = "\n".join(ls)
    if len(txt) > MAX_CHARS:
        txt = txt[:MAX_CHARS // 2] + "\n[... trecho omitido ...]\n" + txt[-MAX_CHARS // 2:]
    return txt, len(ls)


# --------------------------------------------------------------------------- tempo (deterministico, sem modelo)
def _tempos(ms):
    lead = [m for m in ms if m.get("de") == "lead"]
    eq = [m for m in ms if m.get("de") == "equipe" and (m.get("texto") or m.get("midia"))]
    if not lead:
        return {}
    c = _sp(lead[0]["_dt"])
    # tempo de cada resposta da equipe a um bloco do lead
    resp, aguardando = [], None
    for m in ms:
        if m.get("de") == "lead":
            aguardando = aguardando or m["_dt"]
        elif m.get("de") == "equipe" and aguardando:
            resp.append((m["_dt"] - aguardando).total_seconds() / 60.0)
            aguardando = None
    resp.sort()
    ult = ms[-1]
    return {"chegada_hora": c.hour, "chegada_dia_semana": c.weekday(), "chegada_data": c.date().isoformat(),
            "comercial": c.weekday() < 6 and 8 <= c.hour < 19,
            "respostas_n": len(resp), "resposta_mediana_min": round(resp[len(resp) // 2], 1) if resp else None,
            "resposta_max_min": round(resp[-1], 1) if resp else None,
            "msgs_lead": len(lead), "msgs_equipe": len(eq),
            "ultima_de": ult.get("de"), "dias_conversa": round((ms[-1]["_dt"] - ms[0]["_dt"]).total_seconds() / 86400, 1),
            "lead_sem_resposta_no_fim": ult.get("de") == "lead"}


# --------------------------------------------------------------------------- leitura pelo modelo
OBJ = ["preco_caro", "vai_pensar", "consultar_conjuge_familia", "distancia_localizacao", "horario_agenda",
       "ja_tem_outro_lugar", "cirurgiao_indicou_outro", "convenio_plano", "duvida_eficacia_necessidade",
       "medo_dor_desconforto", "quer_so_drenagem_avulsa", "pagamento_parcelamento", "outro"]
RESP_OBJ = ["contornou_bem", "contornou_fraco", "deu_desconto_direto", "ignorou", "nao_respondeu"]
PERDA = ["equipe_nao_respondeu", "lead_sumiu_antes_do_preco", "lead_sumiu_apos_preco", "lead_sumiu_apos_convite",
         "recusou_avaliacao", "agendou_e_nao_compareceu", "fechou_com_concorrente", "objecao_nao_contornada",
         "equipe_parou_de_retomar", "ainda_em_andamento", "converteu", "nao_se_aplica"]
ETAPA = ["so_primeiro_contato", "conversa_qualificando", "recebeu_preco", "convidado_avaliacao",
         "aceitou_avaliacao", "agendou", "compareceu", "comprou"]

_SCHEMA = {"type": "object", "properties": {
    "e_lead_de_venda": {"type": "boolean"},
    "servico_buscado": {"type": "string"},
    "etapa_max": {"type": "string", "enum": ETAPA},
    "funil": {"type": "object", "properties": {k: {"type": "boolean"} for k in (
        "equipe_respondeu", "lead_engajou", "lead_pediu_preco", "recebeu_preco", "convidado_avaliacao",
        "convite_com_2_horarios", "aceitou_avaliacao", "agendou")}},
    "preco_como": {"type": "string", "enum": ["nao_passou", "faixa_e_avaliacao_define", "valor_fechado", "so_avaliacao_150"]},
    "ponto_perda": {"type": "string", "enum": PERDA},
    "quem_parou": {"type": "string", "enum": ["lead", "equipe", "ninguem"]},
    "objecoes": {"type": "array", "items": {"type": "object", "properties": {
        "tipo": {"type": "string", "enum": OBJ},
        "trecho": {"type": "string", "description": "ate 160 caracteres, frase do lead, sem nomes nem telefone"},
        "resposta": {"type": "string", "enum": RESP_OBJ}}, "required": ["tipo", "resposta"]}},
    "metodo": {"type": "object", "properties": {k: {"type": "string", "enum": ["sim", "nao", "nao_se_aplica"]} for k in (
        "acolheu_pelo_nome_e_contexto", "perguntou_cirurgia_e_data", "perguntou_cidade_bairro", "mostrou_autoridade_metodo",
        "explicou_por_que_avaliacao", "preco_em_faixa", "convidou_avaliacao", "ofereceu_2_horarios",
        "usou_escassez_verdadeira", "retomou_lead_parado", "respondeu_todas_as_perguntas")}},
    "retomadas_da_equipe": {"type": "integer"},
    "chegou_ponto_decisao": {"type": "boolean"},
    "sinal_ponto_decisao": {"type": "string", "description": "o que mostrou o ponto (ex.: perguntou valor), sem nomes"},
    "erro_sem_convite_apos_ponto": {"type": "boolean"},
    "esfriou_no_ponto": {"type": "boolean"},
    "retomada_fraca": {"type": "boolean"},
    "preco_pedido_pela_lead": {"type": "boolean"},
    "tom": {"type": "integer", "minimum": 1, "maximum": 5},
    "destaque": {"type": "string", "enum": ["exemplo_bom", "exemplo_ruim", "comum"]},
    "por_que_destaque": {"type": "string"},
    "momento_decisivo": {"type": "string", "description": "1 frase: o momento em que a venda foi ganha ou perdida"},
    "resumo": {"type": "string", "description": "2 frases, sem nomes"}},
    "required": ["e_lead_de_venda", "chegou_ponto_decisao", "erro_sem_convite_apos_ponto", "retomada_fraca", "etapa_max", "funil", "preco_como", "ponto_perda", "quem_parou", "objecoes",
                 "metodo", "tom", "destaque", "momento_decisivo", "resumo"]}

_SYS = """Voce audita conversas comerciais de WhatsApp do Instituto Dayane Mafra (pos-operatorio de cirurgia plastica,
drenagem, estetica e laser em Barueri/Alphaville). Seu trabalho e descobrir ONDE e POR QUE a venda avanca ou se perde.

Processo comercial correto do Instituto: acolher (nome, cirurgia, data, cirurgiao, cidade) -> mostrar autoridade/metodo
-> preco SEMPRE em faixa/media dizendo que a Avaliacao define o valor final (nunca valor fechado) -> convidar para a
AVALIACAO (presencial ou online) oferecendo 2 horarios -> retomar o lead parado em ate 24h.

REGRAS APROVADAS PELO XANDAO (valem para qualquer analise de vendas):
1. Leia a conversa INTEIRA, do comeco ao fim, antes de julgar. Nunca trechos.
2. Ponto de decisao: so existe erro de conducao depois que a lead foi aquecida e mostra que esta decidindo (perguntou
   valor, pagamento ou agenda; disse que gostou ou que quer; reagiu bem a uma oferta). Lead em qualificacao nao conta.
3. Erros medidos: (a) chegou ao ponto e nao recebeu proposta de Avaliacao com 2 horarios; (b) esfriou no ponto e a
   retomada foi fraca: nada no mesmo dia, ou no dia seguinte sem ligacao, audio ou horarios. Mensagem longa nao conta.
4. Preco: passar preco quando a lead pede esta certo. O erro e passar VALOR FECHADO em vez de faixa "de X a Y".
5. Fechamento: o padrao e conduzir para a Avaliacao. Entrada para garantir condicao so com prazo real (campanha com data).
6. Voce nao escreve numeros agregados: eles sao calculados depois.

Regras:
- Julgue pelo que esta escrito. Nao invente. Se nao da para saber, use 'nao_se_aplica' ou false.
- [audio sem transcricao] significa que houve fala que voce nao pode ler: nao conclua o conteudo dela.
- 'agendou' so e true se a conversa mostra data/horario combinado. 'compareceu'/'comprou' em etapa_max so se a conversa
  ou os FATOS DO SISTEMA mostrarem.
- Trechos de objecao: copie no maximo 160 caracteres da fala do lead, trocando nomes por [nome].
- e_lead_de_venda=false para cliente tratando logistica, fornecedor, engano, equipe interna.
- destaque: exemplo_bom = conversa que deveria virar script; exemplo_ruim = erro que deveria virar treinamento.
Responda SOMENTE pela ferramenta."""

def _ler(fk, ficha, ms):
    import jarbas as _j
    txt, n = _transcript(ms)
    v = ficha.get("vendas") or {}
    crm = ficha.get("crm") or {}
    fatos = ("FATOS DO SISTEMA: etapa no CRM=%s; orcamentos=%s; vendas ganhas=%s; origem=%s"
             % (crm.get("estagio") or "sem oportunidade", v.get("orcamentos", 0), v.get("ganhos", 0), ficha.get("origem")))
    out = _j._struct_call(MODEL, _SYS, fatos + "\n\nCONVERSA:\n" + txt, _SCHEMA, "registrar_diagnostico",
                          max_tokens=1800, timeout=90)
    return out, n


# --------------------------------------------------------------------------- universo
def _universo(desde, ate):
    out = []
    for d in _db().collection(COLL_LEADS).stream():
        x = d.to_dict() or {}
        if x.get("interno") or x.get("tipo_contato") not in (None, "lead"):
            continue
        if (x.get("identidade") or "") == "cliente":
            continue
        ch = x.get("data_chegada_sp") or ""
        if not ch or ch < desde or ch > ate:
            continue
        out.append((d.id, x))
    return out

def _rodar(desde, ate, refazer, limite):
    ST.update({"rodando": True, "inicio": time.strftime("%Y-%m-%dT%H:%M:%S"), "fim": None, "feitas": 0,
               "puladas": 0, "erros": 0, "ultimo_erro": None, "desde": desde, "ate": ate})
    try:
        uni = _universo(desde, ate)
        ST["universo"] = len(uni)
        db = _db()
        for fk, ficha in uni[:limite]:
            ref = db.collection(COLL_DIAG).document(fk)
            try:
                ms = _msgs(fk)
                if not ms:
                    ST["puladas"] += 1; continue
                marca = ms[-1].get("id") or ms[-1].get("data")
                ant = ref.get()
                antd = ant.to_dict() if ant.exists else {}
                if not refazer and antd.get("versao") == VERSAO and antd.get("ultima_msg") == marca:
                    ST["puladas"] += 1; continue
                leitura = None
                for _t in range(4):
                    try:
                        leitura, n = _ler(fk, ficha, ms); break
                    except Exception as _e:
                        if "429" in str(_e) or "rate" in str(_e).lower() or "overloaded" in str(_e).lower():
                            time.sleep(60 * (_t + 1)); continue
                        raise
                if leitura is None:
                    raise RuntimeError("limite da API apos 4 tentativas")
                ref.set({"versao": VERSAO, "ultima_msg": marca, "msgs_lidas": n, "lido_em": dt.datetime.utcnow().isoformat() + "Z",
                         "modelo": MODEL, "tempos": _tempos(ms), "leitura": leitura,
                         "expira_em": dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=365)})
                ST["feitas"] += 1
            except Exception as e:
                ST["erros"] += 1; ST["ultimo_erro"] = repr(e)[:200]
            time.sleep(float(os.environ.get("DIAG_PAUSA", "1.5")))
    finally:
        ST["rodando"] = False
        ST["fim"] = time.strftime("%Y-%m-%dT%H:%M:%S")


# --------------------------------------------------------------------------- midia
def midia():
    por = Counter()
    tipos = Counter()
    for d in _db().collection(COLL_CONV).stream():
        for sub in d.reference.collections():
            if not sub.id.startswith("msgs_"):
                continue
            mes = sub.id[5:]
            for m in sub.stream():
                x = m.to_dict() or {}
                de = x.get("de") if x.get("de") in ("lead", "equipe") else "outro"
                por[(mes, de, "total")] += 1
                if not x.get("midia"):
                    continue
                t = (x.get("tipo") or "midia").lower()
                g = "audio" if t in ("audio", "ptt", "voice") else ("video" if t == "video" else
                    ("imagem" if t in ("image", "photo", "sticker") else "outro"))
                tipos[t] += 1
                por[(mes, de, g)] += 1
                if g == "audio" and (x.get("transcricao") or "").strip():
                    por[(mes, de, "audio_transcrito")] += 1
    meses = {}
    for (mes, de, k), n in por.items():
        meses.setdefault(mes, {}).setdefault(de, {})[k] = n
    for mes, dd in meses.items():
        for de, c in dd.items():
            tot = c.get("total") or 1
            c["pct_audio"] = round(100.0 * c.get("audio", 0) / tot, 1)
            c["pct_video"] = round(100.0 * c.get("video", 0) / tot, 1)
            c["pct_audio_ja_transcrito"] = round(100.0 * c.get("audio_transcrito", 0) / (c.get("audio") or 1), 1)
    return {"por_mes": meses, "tipos_brutos": dict(tipos)}


# --------------------------------------------------------------------------- export anonimo
def export():
    leads = {d.id: (d.to_dict() or {}) for d in _db().collection(COLL_LEADS).stream()}
    out = []
    for d in _db().collection(COLL_DIAG).stream():
        x = d.to_dict() or {}
        f = leads.get(d.id) or {}
        v = f.get("vendas") or {}
        out.append({
            "id": _anon(d.id), "atendente": (f.get("crm") or {}).get("vendedor") or (f.get("conduta") or {}).get("atendente"),
            "origem": f.get("origem"), "origem_codigo": f.get("origem_codigo"), "campanha": f.get("campanha_tintim"),
            "crm_estagio": (f.get("crm") or {}).get("estagio"), "crm_tem_oportunidade": bool((f.get("crm") or {}).get("uuid")),
            "orcamentos": v.get("orcamentos", 0), "ganhos": v.get("ganhos", 0),
            "ganho_centavos": v.get("ganho_centavos", 0), "aberto_centavos": v.get("aberto_centavos", 0),
            "primeira_resposta_min": (f.get("conduta") or {}).get("primeira_resposta_min"),
            "nota_abordagem": f.get("nota"), "tempos": x.get("tempos"), "leitura": x.get("leitura"),
            "msgs_lidas": x.get("msgs_lidas"), "versao": x.get("versao")})
    return {"gerado_em": dt.datetime.utcnow().isoformat() + "Z", "n": len(out), "linhas": out}


# --------------------------------------------------------------------------- rotas
router = APIRouter()

def _auth(x_idm_secret, authorization):
    if not _admin_ok or not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")

@router.get("/admin/diagnostico/midia")
def rota_midia(x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    _auth(x_idm_secret, authorization)
    return midia()

@router.post("/admin/diagnostico/rodar")
def rota_rodar(desde: str = "2026-10-02", ate: str = "2026-11-05", refazer: bool = False, limite: int = 2000,
               x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    _auth(x_idm_secret, authorization)
    if ST["rodando"]:
        return {"ok": True, "ja_rodando": True, **ST}
    threading.Thread(target=_rodar, args=(desde, ate, refazer, max(1, min(limite, 3000))), daemon=True).start()
    return {"ok": True, "iniciado": True, "desde": desde, "ate": ate}

@router.get("/admin/diagnostico/status")
def rota_status(x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    _auth(x_idm_secret, authorization)
    n = sum(1 for _ in _db().collection(COLL_DIAG).select([]).stream())
    return {**ST, "gravados_total": n}

@router.get("/admin/diagnostico/export")
def rota_export(x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    _auth(x_idm_secret, authorization)
    return export()


# --------------------------------------------------------------------------- disparo pelo banco (30/11)
CTL = "escuta_diagnostico_ctl"

def _vigia():
    time.sleep(90)
    while True:
        try:
            ref = _db().collection(CTL).document("pedido")
            x = (ref.get().to_dict() or {})
            if x.get("status") == "pendente" and not ST["rodando"]:
                ref.set({"status": "rodando", "iniciado_em": dt.datetime.utcnow().isoformat() + "Z"}, merge=True)
                _rodar(x.get("desde") or "2026-10-02", x.get("ate") or "2026-11-29", bool(x.get("refazer")), int(x.get("limite") or 3000))
                ref.set({"status": "concluido", "concluido_em": dt.datetime.utcnow().isoformat() + "Z",
                         "resultado": {k: ST.get(k) for k in ("universo", "feitas", "puladas", "erros", "ultimo_erro")}}, merge=True)
            elif x.get("status") == "rodando" and not ST["rodando"]:
                ref.set({"status": "pendente", "obs": "reiniciado (deploy/restart): retomando de onde parou"}, merge=True)
            elif ST["rodando"]:
                ref.set({"progresso": {k: ST.get(k) for k in ("universo", "feitas", "puladas", "erros", "ultimo_erro")},
                         "atualizado_em": dt.datetime.utcnow().isoformat() + "Z"}, merge=True)
        except Exception as e:
            print("[diagnostico] vigia:", repr(e)[:160], flush=True)
        time.sleep(120)

threading.Thread(target=_vigia, daemon=True).start()
