# -*- coding: utf-8 -*-
"""
IDM - ORIGEM AUTOMATICA (03/12/2026, regra do Xandao): o Jarbas IDM poe a origem em TODAS as oportunidades;
a equipe nao atribui origem.
A cada 15 min (ORIGEM_MODO: "ativo" (padrao desde 03/12) = grava e avisa; "observar" = so calcula e mostra no /saude; "0" = desligado):
 1) Oportunidade SEM origem -> procura prova e grava so o campo origem (confere campo a campo depois).
    Prova, nesta ordem (as mesmas do REGISTRO-Origens-CE-2026-12-03 no vault):
      a) forte: campanha do TimTim ou 1a mensagem do lead (frase do anuncio, da Bio, do site, "me indicou");
      b) conversa: o que o lead escreveu, resposta a "como nos conheceu", leitura da IA do IDM;
      c) paciente: veio do sistema antigo (Zandu/CRM/Lipari) ou comprou/foi atendido ANTES da oportunidade -> Base.
    Duas provas fortes diferentes = nao grava (fica para revisao).
 2) Origem MUDADA por outra pessoa (foto em escuta_origem/estado) -> volta para a anterior e avisa a dona.
 3) Oportunidade NOVA criada pela equipe ja com origem e sem prova na conversa -> tira a origem e pede a pergunta.
    (Criada pelo Jarbas IDM ou pelo gatilho do CE: aceita.)
 4) Sem prova, aberta, criada depois do inicio da regra e ha 2 h+: avisa a dona para perguntar
    "Como voce conheceu o Instituto?" na conversa (1x por oportunidade). O IDM grava sozinho quando a resposta chegar.
Avisos: WhatsApp da dona (Julia/Isadora; sem dona -> as duas), 9h-20h, + "Atencao agora" + /saude.
"""
import os, re, json, time, unicodedata, datetime as dt

import firebase_writer as _fw
import motor_cruzamento as _cruz

MODO = os.environ.get("ORIGEM_MODO", "ativo")          # observar | ativo | 0
REVERTE = os.environ.get("ORIGEM_REVERTE", "1") == "1"
INICIO_REGRA = os.environ.get("ORIGEM_INICIO", "2026-12-03T18:00:00")   # UTC: so pergunta para oportunidade criada depois
ALINHAR = os.environ.get("ORIGEM_ALINHAR", "1") == "1"   # 04/12: ligado com OK do Xandao     # corrige oportunidade de lead que diverge da regra unica
MAX_GRAVA = int(os.environ.get("ORIGEM_MAX_GRAVA", "30"))
JARBAS_PROF = 114902
FILA_ID = int(os.environ.get("FILA_SELLER_ID", "96191"))
DONA_FONE = {96854: "julia", 103957: "isadora"}

# ids das origens oficiais no CE (o CE nao deixa renomear origem em uso: "Base" = Base de clientes)
ORIG = {"Base de clientes": 447905, "Tráfego Pago": 587936, "Instagram": 392728, "Google": 392726,
        "Indicação": 392727, "Página Bio": 447442, "Site": 447251, "IA (ChatGPT)": 591831,
        "Relacionamento Dayane": 446955, "Outro": 446856}
NOME_ID = {v: k for k, v in ORIG.items()}
OC = {"trafego_pago": "Tráfego Pago", "organico_bio": "Página Bio", "organico_site": "Site", "organico_google": "Google",
      "organico_instagram": "Instagram", "relacionamento_indicacao": "Indicação"}
DECL = {"instagram": "Instagram", "anuncio": "Tráfego Pago", "google": "Google", "site": "Site",
        "indicacao_paciente": "Indicação", "indicacao_cirurgiao": "Indicação", "indicacao_outro": "Indicação",
        "ja_e_cliente": "Base de clientes"}
RX = [("Tráfego Pago", re.compile(r"\b(vi|vim pelo|do|pelo|no|num|esse|seu) (anuncio|propaganda)\b|\bfacebook\b")),
      ("Página Bio", re.compile(r"\b(link|pagina) da bio\b|\bvim da bio\b")),
      ("Indicação", re.compile(r"\b(fui|foi|me) indicad|\bme indic(ou|aram)\b|\bindicacao d[aeo] (minha|meu|uma|um|sua|seu)\b|\bpor indicacao\b")),
      ("Google", re.compile(r"\b(no|pelo|pesquisei no|achei no|vi no) google\b")),
      ("Site", re.compile(r"\b(vim pelo|pelo seu|vi no seu|achei no seu) site\b")),
      ("IA (ChatGPT)", re.compile(r"\bchat ?gpt\b|\bgemini\b|inteligencia artificial")),
      ("Instagram", re.compile(r"\b(no|pelo|vi no|te vi no|seu|do) (instagram|insta)\b|\bsigo (voces|vcs|a dayane|o instituto|a day)\b")),
      ("Base de clientes", re.compile(r"\bja (sou|fui) (cliente|paciente)\b|\bja fiz (tratamento|procedimento|sessao|sessoes|drenagem) com voces\b"))]
PERG = re.compile(r"como (nos |voce nos |vc nos )?(conheceu|chegou|encontrou|ficou sabendo)|onde (nos )?(conheceu|encontrou|viu)|por onde (nos )?(conheceu|chegou)")
ZANDU = re.compile(r"zandu|crm|clinicrm|lipari", re.I)
FIM = ("perdido", "desqualific", "ganho")
ST = {"ultima": None, "ok": None, "erro": None, "modo": MODO, "sem_origem": 0, "gravadas": 0, "revertidas": 0,
      "limpas": 0, "perguntas": 0, "avisos": 0, "revisar": [], "faria": [], "ultimas": []}

def _sp_now():
    return dt.datetime.utcnow() - dt.timedelta(hours=3)

def _norm(s):
    s = unicodedata.normalize("NFKD", str(s or "").lower())
    return "".join(c for c in s if not unicodedata.combining(c))

def _etapa(o):
    st = o.get("stage")
    return (st.get("name") if isinstance(st, dict) else st) or ""

def _fone(o):
    c = o.get("customer") or {}
    ph = c.get("phone")
    return _cruz._fone(ph.get("number") if isinstance(ph, dict) else ph)

def _ce(method, path, body=None):
    import donos as _don
    return _don._req(method, path, body)

# ---------- prova ----------
def _msgs(db, f10):
    out = []
    for col in db.collection("escuta_conversas").document(f10).collections():
        for m in col.stream():
            d = m.to_dict() or {}
            out.append((str(d.get("data") or d.get("data_raw") or ""), d.get("de"),
                        (d.get("texto") or "") + ((" " + d["transcricao"]) if d.get("transcricao") else "")))
    out.sort(key=lambda m: m[0])
    return out

def _base_prova(o):
    """Paciente que ja era cliente antes desta oportunidade -> texto da prova, senao None."""
    c = o.get("customer") or {}
    if c.get("entity_type") != "patient" or not o.get("customer_id"):
        return None
    p = _ce("GET", "person/patient/%s" % o["customer_id"]) or {}
    p = p.get("data") or p
    if ZANDU.search(str(p.get("origin") or "")):
        return "paciente do sistema antigo (%s)" % p.get("origin")
    try:   # created_at da oportunidade vem em UTC; a linha do tempo vem no horario de Sao Paulo
        cri = (dt.datetime.fromisoformat(str(o.get("created_at"))[:19]) - dt.timedelta(hours=3)).strftime("%Y-%m-%d")
    except Exception:
        cri = str(o.get("created_at") or "")[:10]
    t = _ce("GET", "timeline/person/%s?page=1&per_page=100" % o["customer_id"]) or {}
    for e in (t.get("data") or []):
        if re.search(r"order_created|title_parcel_received|sale_quote_won|consultation_done|appointment_finished", str(e.get("type"))) \
                and str(e.get("created_at"))[:10] < cri:
            return "atendimento/compra antes da oportunidade (%s %s)" % (e.get("type"), str(e.get("created_at"))[:10])
    return None

def prova(db, o, ficha):
    """-> (origem_oficial | None, texto_da_prova, revisar_bool)"""
    f = ficha or {}
    ia = f.get("ia") or {}
    duras, moles = {}, {}
    if OC.get(f.get("origem_codigo")):
        duras.setdefault(OC[f["origem_codigo"]], "1a mensagem: %s" % str(f.get("primeira_msg_lead") or "")[:100])
    if f.get("campanha_tintim"):
        duras.setdefault("Tráfego Pago", "anuncio rastreado (TimTim): %s" % str(f["campanha_tintim"])[:80])
    if DECL.get(ia.get("origem_declarada")):
        moles.setdefault(DECL[ia["origem_declarada"]], "leitura da conversa pela IA: %s" % str(ia.get("resumo") or "")[:100])
    f10 = _fone(o)
    if f10 and f:
        ms = _msgs(db, f10)
        for i, (_, de, tx) in enumerate(ms):
            t = _norm(tx)
            if de == "lead":
                for nome, rx in RX:
                    if rx.search(t):
                        moles.setdefault(nome, "lead escreveu: %s" % tx[:100])
            elif de == "equipe" and PERG.search(t):
                for _, de2, tx2 in [m for m in ms[i + 1:] if m[1] == "lead"][:3]:
                    t2 = _norm(tx2)
                    hit = ("Instagram" if "insta" in t2 else "Google" if "google" in t2 else "Site" if re.search(r"\bsite\b", t2)
                           else "Indicação" if re.search(r"indic|amig|medic|doutor|dr\.? |cirurgi", t2)
                           else "Tráfego Pago" if re.search(r"anuncio|propaganda|facebook", t2)
                           else "IA (ChatGPT)" if re.search(r"chat ?gpt|gemini", t2) else None)
                    if hit:
                        moles.setdefault(hit, "respondeu a pergunta de origem: %s" % tx2[:100])
    if len(duras) == 1:
        k = list(duras)[0]
        return k, duras[k], False
    if len(duras) > 1:
        return None, "provas fortes diferentes: " + " x ".join(duras), True
    base = None
    if "Base de clientes" in moles or not moles:
        base = _base_prova(o)
    if "Base de clientes" in moles and not base and (o.get("customer") or {}).get("entity_type") != "patient":
        moles.pop("Base de clientes")
    if len(moles) == 1:
        k = list(moles)[0]
        return k, moles[k], False
    if len(moles) > 1:
        if "Base de clientes" in moles and base:
            return "Base de clientes", "IA: ja e cliente + " + base, False
        return None, "conversa aponta " + " x ".join(moles), True
    if base:
        return "Base de clientes", base, False
    return None, "", False

# ---------- gravacao ----------
_CHK = ("title", "customer_id", "crm_pipeline_id", "crm_pipeline_stage_id", "seller_id", "priority", "amount",
        "observations", "expected_close_date", "sale_quote_id", "finished_at", "reasons_observations")

def _snap(o):
    s = {k: o.get(k) for k in _CHK}
    s["tags"] = ",".join(sorted(o.get("tags_uuids") or []))
    s["reasons"] = json.dumps([r.get("id") if isinstance(r, dict) else r for r in (o.get("reasons") or [])])
    return s

def grava(uuid, origin_id):
    """Troca SO a origem. True se gravou e nada mais mudou."""
    g = _ce("GET", "crm/opportunity/" + uuid) or {}
    o = g.get("data") or g
    if not o.get("uuid"):
        raise RuntimeError("oportunidade nao encontrada")
    if o.get("origin_id") == origin_id:
        return True
    antes = _snap(o)
    b = {"title": o.get("title"), "customer_id": o.get("customer_id"), "crm_pipeline_id": o.get("crm_pipeline_id"),
         "crm_pipeline_stage_id": o.get("crm_pipeline_stage_id"), "seller_id": o.get("seller_id"), "origin_id": origin_id,
         "priority": o.get("priority"), "amount": o.get("amount") or 0, "observations": o.get("observations"),
         "expected_close_date": o.get("expected_close_date"), "tags_uuids": o.get("tags_uuids") or []}
    if o.get("reasons"):
        b["reasons"] = [r.get("id") if isinstance(r, dict) else r for r in o["reasons"]]
        b["reasons_observations"] = o.get("reasons_observations")
    _ce("PUT", "crm/opportunity/" + uuid, b)
    c = _ce("GET", "crm/opportunity/" + uuid) or {}
    n = c.get("data") or c
    dif = [k for k, v in _snap(n).items() if antes[k] != v]
    if dif or n.get("origin_id") != origin_id:
        raise Conferencia(n.get("origin_id"), "campo mudou alem da origem: %s" % ",".join(dif) if dif else "origem nao ficou gravada")
    return True

class Conferencia(Exception):
    """PUT feito, mas a conferencia falhou: guarda a origem que ficou no CE."""
    def __init__(self, origem_ficou, msg):
        super().__init__(msg)
        self.origem_ficou = origem_ficou

def _criador(o):
    """professional_id de quem criou a oportunidade (linha do tempo da pessoa)."""
    t = _ce("GET", "timeline/person/%s?page=1&per_page=100" % o.get("customer_id")) or {}
    for e in (t.get("data") or []):
        if e.get("type") == "opportunity_created" and e.get("crm_opportunity_uuid") == o.get("uuid"):
            return e.get("professional_id")
    return None

# ---------- rodada ----------
def _nomes(o):
    return [DONA_FONE[o.get("seller_id")]] if o.get("seller_id") in DONA_FONE else ["julia", "isadora"]

def _item(a, agora):
    """Aviso pronto para a fila: chave unica, para quem vai e o texto da linha."""
    o = a["o"]
    c = o.get("customer") or {}
    ph = c.get("phone")
    tel = (ph.get("national_number") or ph.get("number")) if isinstance(ph, dict) else (ph or "")
    nome = c.get("name") or "?"
    if a["tipo"] == "perguntar":
        chave = "perg:" + a["uuid"]
        linha = "• %s · %s\n  Pergunte na conversa: \"Como você conheceu o Instituto?\"" % (nome, tel)
    else:
        chave = "%s:%s:%s" % (a["tipo"], a["uuid"], agora.isoformat(timespec="minutes"))
        if a["tipo"] == "reverter":
            linha = "• %s · %s: a origem foi trocada para *%s*. O Jarbas voltou para *%s*." % (nome, tel, a.get("de"), a.get("para"))
        elif a["tipo"] == "corrigir":
            linha = "• %s · %s: origem *%s* trocada por *%s* (prova: %s)." % (nome, tel, a.get("de"), a.get("para"), str(a.get("prova") or "")[:80])
        else:
            linha = "• %s · %s: origem *%s* retirada (sem prova na conversa). Pergunte: \"Como você conheceu o Instituto?\"" % (nome, tel, a.get("de"))
    return {"chave": chave, "nomes": _nomes(o), "linha": linha, "urgente": a["tipo"] != "perguntar",
            "em": agora.isoformat(timespec="seconds")}

def _pendentes(db, itens):
    db.collection("escuta_origem").document("pendentes").set({"itens": itens, "gerado_ts": time.time()})

def rodar(motivo="poll"):
    agora = _sp_now()
    ST.update({"ultima": agora.isoformat(timespec="seconds"), "erro": None, "modo": MODO})
    if MODO == "0":
        ST["ok"] = None
        try:
            _pendentes(_fw._get_db(), [])
        except Exception:
            pass
        return dict(ST)
    ativo = MODO == "ativo"
    try:
        db = _fw._get_db()
        opps, err = _cruz._api_interna_all("api/crm/opportunity?per_page=100")
        if err or not opps:
            raise RuntimeError("lista CRM: %s" % (err or "vazia"))
        ref = db.collection("escuta_origem").document("estado")
        s = ref.get()
        est = (s.to_dict() or {}) if s.exists else {}
        base = est.get("base") or {}
        aval = est.get("aval") or {}
        avisados = dict(est.get("avisados_em") or {})      # "chave|nome" -> quando foi enviado
        fila_av = list(est.get("fila_avisos") or [])        # avisos de reverter/corrigir/limpar ainda nao enviados
        travadas = dict(est.get("travadas") or {})          # PUT deu diferenca na conferencia: nao mexe mais, so revisar
        ult_env = dict(est.get("ult_envio") or {})          # nome -> ultimo envio (perguntas no maximo 1x por hora)
        primeira = not base
        regra = {}
        try:   # 03/12: regra unica de origem (origem_regra.py) calcula e guarda para todos os contatos
            import origem_regra as _rg
            regra = _rg.atualizar(db, opps)
        except Exception as _erg:
            print("[origem] regra unica:", repr(_erg)[:150], flush=True)
        usar_regra = bool(regra) and _rg.usar()
        def _prova(o):
            """Origem da oportunidade: regra unica (ORIGEM_REGRA=1) ou a prova antiga deste modulo."""
            if usar_regra:
                r = _rg.da_oportunidade(regra.get(_fone(o) or ""), o.get("uuid"))
                return (r.get("origem") if r.get("grupo") != "fora" else None), r.get("prova") or "", bool(r.get("revisar"))
            return prova(db, o, _ficha(o))
        diverg = []
        _fc = {}
        def _ficha(o):
            f = _fone(o)
            if not f:
                return None
            if f not in _fc:
                d = db.collection("escuta_leads").document(f).get()
                _fc[f] = (d.to_dict() or {}) if d.exists else None
            return _fc[f]
        acoes, perg, revisar, sem = [], [], [], 0
        for o in opps:
            u, oid = o.get("uuid"), o.get("origin_id")
            if not u:
                continue
            if primeira:
                base[u] = oid
                continue
            nome = (o.get("customer") or {}).get("name")
            if u in travadas:
                base[u] = oid
                continue
            ab = not _etapa(o).lower().startswith(FIM)
            try:
                # 2) mudada por outra pessoa
                if u in base and base[u] != oid:
                    if not REVERTE:
                        base[u] = oid
                        continue
                    if base[u] is None:   # estava vazia e alguem pos: se a conversa prova a mesma origem, aceita
                        pv, _, _ = _prova(o)
                        if pv and ORIG.get(pv) == oid:
                            base[u] = oid
                            continue
                    ant = base[u]
                    acoes.append({"tipo": "reverter", "uuid": u, "nome": nome,
                                  "de": NOME_ID.get(oid, oid or "sem origem"), "para": NOME_ID.get(ant, ant or "sem origem"), "o": o, "id": ant})
                    continue
                # 3) nova com origem: quem criou?
                if u not in base and oid:
                    if not ab:     # ja fechada (ganha/perdida/desqualificada): nao mexe
                        base[u] = oid
                        continue
                    cri = _criador(o)
                    if cri in (JARBAS_PROF, FILA_ID, None):
                        base[u] = oid
                        continue
                    pv, txt, rev = _prova(o)
                    para = ORIG.get(pv) if pv else None
                    if para == oid:
                        base[u] = oid
                        continue
                    acoes.append({"tipo": "corrigir" if para else "limpar", "uuid": u, "nome": nome,
                                  "de": NOME_ID.get(oid, oid), "para": pv or "sem origem", "prova": txt, "o": o, "id": para})
                    continue
                if u not in base:
                    base[u] = oid
                # 5) regra unica x CE: divergencia em oportunidade de lead (sempre lista; corrige so com ORIGEM_ALINHAR=1)
                rr = _rg.da_oportunidade(regra.get(_fone(o) or ""), u) if regra else {}
                # 04/12 (Xandao: "corrigir tudo"): todos os funis, abertas e fechadas; so prova forte/da gestao e so com o
                # calculo da versao atual da regra. Correcao de dado antigo nao gera aviso para a equipe.
                if oid and rr.get("origem") and rr.get("grupo") != "fora" and ORIG.get(rr["origem"]) != oid and NOME_ID.get(oid) not in ("Relacionamento Dayane", "Outro"):
                    diverg.append({"nome": nome, "ce": NOME_ID.get(oid, oid), "regra": rr["origem"],
                                   "prova": str(rr.get("prova") or "")[:90], "forca": rr.get("forca"), "aberta": ab})
                    if usar_regra and ALINHAR and rr.get("forca") in ("forte", "gestao") and rr.get("versao") in _rg.VERSOES_ORIGEM:
                        acoes.append({"tipo": "corrigir", "uuid": u, "nome": nome, "de": NOME_ID.get(oid, oid), "para": rr["origem"],
                                      "prova": rr.get("prova"), "o": o, "id": ORIG[rr["origem"]], "silencioso": True})
                        continue
                # 1) sem origem
                if not oid:
                    sem += 1
                    _fi = _ficha(o) or {}
                    carimbo = "%s|%s|%s" % (o.get("last_whatsapp_incoming_at") or "-", _fi.get("ia_em") or "-", _fi.get("origem_codigo") or "-")
                    if usar_regra:
                        carimbo = "regra|" + str((regra.get(_fone(o) or "") or {}).get("carimbo") or "-")
                    if aval.get(u) != carimbo:
                        pv, txt, rev = _prova(o)
                        if pv:
                            acoes.append({"tipo": "gravar", "uuid": u, "nome": nome,
                                          "de": "sem origem", "para": pv, "prova": txt, "o": o, "id": ORIG[pv]})
                            continue
                        aval[u] = carimbo   # so marca quando NAO achou prova
                        if rev:
                            revisar.append({"nome": nome, "motivo": txt})
                    # 4) pedir a pergunta
                    if ab and str(o.get("created_at") or "") >= INICIO_REGRA \
                            and any(("perg:%s|%s" % (u, n)) not in avisados for n in _nomes(o)):
                        try:
                            cri_dt = dt.datetime.fromisoformat(str(o.get("created_at"))[:19])
                            horas = (dt.datetime.utcnow() - cri_dt).total_seconds() / 3600
                        except Exception:
                            horas = 0
                        if horas >= 2:
                            perg.append({"tipo": "perguntar", "uuid": u, "nome": nome, "o": o})
            except Exception as e:   # uma oportunidade com problema nao derruba a rodada
                revisar.append({"nome": nome, "motivo": "erro ao avaliar: %s" % repr(e)[:100]})
        # executa
        feitas, tent = [], 0
        for a in acoes:
            item = {k: a.get(k) for k in ("tipo", "nome", "de", "para", "prova")}
            if not ativo:
                feitas.append(item)
                if a["tipo"] != "gravar":   # observar: aceita o que esta la, para nao acumular reversao em massa ao ligar
                    base[a["uuid"]] = a["o"].get("origin_id")
                continue
            if tent >= MAX_GRAVA:
                break
            tent += 1
            alvo = a.get("id")
            try:
                grava(a["uuid"], alvo)
                base[a["uuid"]] = alvo
                feitas.append(item)
                if a["tipo"] != "gravar" and not a.get("silencioso"):
                    fila_av.append(_item(a, agora))
            except Conferencia as e:
                base[a["uuid"]] = e.origem_ficou
                travadas[a["uuid"]] = {"nome": a.get("nome"), "motivo": str(e)[:120], "em": agora.isoformat(timespec="seconds")}
                revisar.append({"nome": a.get("nome"), "motivo": "travada para revisar: %s" % str(e)[:100]})
            except Exception as e:
                try:   # se o PUT entrou e so a leitura falhou, a base tem que ficar com o que esta no CE
                    g = _ce("GET", "crm/opportunity/" + a["uuid"]) or {}
                    base[a["uuid"]] = (g.get("data") or g).get("origin_id", base.get(a["uuid"]))
                except Exception:
                    pass
                revisar.append({"nome": a.get("nome"), "motivo": "falha ao gravar: %s" % repr(e)[:100]})
        n_av = 0
        if ativo:
            fila_av = [i for i in fila_av if not i["chave"].startswith("perg:")] + [_item(a, agora) for a in perg]
            n_av, fila_av = _avisa(fila_av, agora, avisados, ult_env)
        else:
            fila_av = []
        avisados = dict(sorted(avisados.items(), key=lambda kv: kv[1])[-3000:])
        ref.set({"base": base, "aval": {k: v for k, v in aval.items() if k in base}, "avisados_em": avisados,
                 "fila_avisos": fila_av[-200:], "travadas": travadas, "ult_envio": ult_env, "modo": MODO,
                 "atualizado_em": agora.isoformat(timespec="seconds")})
        pend_painel = [{"nome": a["nome"], "telefone": ((a["o"].get("customer") or {}).get("phone") or {}).get("number")
                        if isinstance((a["o"].get("customer") or {}).get("phone"), dict) else None,
                        "dona": DONA_FONE.get(a["o"].get("seller_id"), "sem dona").title(), "uuid": a["uuid"]} for a in perg]
        _pendentes(db, pend_painel if ativo else [])
        conta = lambda t: sum(1 for x in feitas if x["tipo"] == t)
        ST.update({"ok": True, "sem_origem": sem, "gravadas": conta("gravar") + conta("corrigir"), "revertidas": conta("reverter"),
                   "limpas": conta("limpar"), "perguntas": len(perg), "avisos": n_av, "revisar": revisar[:20],
                   "travadas": list(travadas.values())[:20], "faria": [] if ativo else feitas[:40],
                   "faria_total": 0 if ativo else len(feitas),
                   "regra_unica": {"usar": usar_regra, "alinhar": ALINHAR, "divergencias": len(diverg), "lista": diverg[:40],
                                   "contatos": len(regra), "calculo": dict(_rg.ST) if regra else None}, "ultimas": (feitas if ativo else [])[:20], "primeira_foto": primeira})
        if feitas:
            print("[origem] modo=%s acoes=%d" % (MODO, len(feitas)), flush=True)
        return dict(ST)
    except Exception as e:
        import traceback; traceback.print_exc()
        ST.update({"ok": False, "erro": repr(e)[:200]})
        return dict(ST)

def _avisa(fila, agora, avisados, ult_env):
    """WhatsApp para a dona (sem dona -> Julia e Isadora), 9h-20h. Fora do horario os avisos ficam na fila.
    Desfeito/corrigido/retirado sai na hora; pedido de pergunta no maximo 1 mensagem por hora por pessoa.
    -> (mensagens enviadas, fila do que ainda falta)"""
    if not fila or not (9 <= agora.hour < 20):
        return 0, fila
    import diario as _d
    import cadencia as _cad
    enviados = 0
    pessoas = sorted({n for i in fila for n in i.get("nomes") or []})
    for n in pessoas:
        meus = [i for i in fila if n in (i.get("nomes") or []) and ("%s|%s" % (i["chave"], n)) not in avisados]
        if not meus:
            continue
        ult = ult_env.get(n)
        recente = False
        try:
            recente = ult and (agora - dt.datetime.fromisoformat(ult)).total_seconds() < 3600
        except Exception:
            pass
        if recente and not any(i.get("urgente") for i in meus):
            continue
        fone = _cad.FONES.get(n)
        if not fone:
            continue
        meus = meus[:20]
        txt = ["📍 Jarbas: origem dos leads. Quem coloca a origem no CE é o Jarbas; não preencha nem troque a origem."]
        txt += [i["linha"] for i in meus]
        txt.append("Quando a cliente responder na conversa, o Jarbas grava sozinho. Se a origem do Jarbas estiver errada, avise o Xandão.")
        try:
            r = _d.enviar("\n".join(txt), fone) or {}
        except Exception as e:
            r = {"ok": False, "erro": repr(e)[:80]}
        if r.get("ok"):
            enviados += 1
            ult_env[n] = agora.isoformat(timespec="seconds")
            for i in meus:
                avisados["%s|%s" % (i["chave"], n)] = agora.isoformat(timespec="seconds")
    resta = []
    for i in fila:
        falta = [n for n in (i.get("nomes") or []) if ("%s|%s" % (i["chave"], n)) not in avisados]
        try:
            velho = (agora - dt.datetime.fromisoformat(i.get("em"))).total_seconds() > 3 * 86400
        except Exception:
            velho = False
        if falta and not velho:
            resta.append(i)
    return enviados, resta

def iniciar(sched):
    if sched is None or MODO == "0":
        return
    sched.add_job(lambda: rodar("poll"), "interval", minutes=15, next_run_time=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=3))
    try:
        import coletor as _col
        _col.registrar_extra("origem_auto", lambda: {k: ST.get(k) for k in ST})
    except Exception as e:
        print("[origem] saude:", repr(e)[:100], flush=True)
    print("[origem] agendado a cada 15 min, modo=%s" % MODO, flush=True)
