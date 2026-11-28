# -*- coding: utf-8 -*-
"""
IDM - MONITOR DO META (28/11/2026, aprovado pelo Xandao).
O Meta e a fonte da verdade de campanha. De hora em hora (24 h, excecao aprovada a regra de 30/10):
  1) le todas as campanhas e anuncios da conta (status real, criacao, gasto, frase pre-preenchida do criativo);
  2) detecta anuncio CRIADO e anuncio que ENTROU NO AR (passou a ACTIVE);
  3) prepara o terreno antes do 1o lead: etiqueta de servico no CE, frase do Meta na regra de origem do IDM,
     registro em escuta_campanhas (frase vinda do Meta, nunca de mensagem de lead);
  4) cruza: gatilho do CE existe para a frase? regra do IDM reconhece? frase repetida em outra campanha ativa?
  5) avisa o Xandao com checklist OK/FALHA; depois confere o 1o lead (TimTim + oportunidade + etiquetas).
1a rodada = linha de base silenciosa (grava tudo, nao avisa).
"""
import re, json, threading, unicodedata, datetime as dt
import firebase_writer as _fw
import meta_ads as _meta

COLL_AD = "escuta_meta_anuncios"
COLL_EST = "escuta_meta_monitor"
ST = {"ultima": None, "ok": None, "erro": None, "anuncios": 0, "ativos": 0, "eventos": 0, "avisos": 0}
_LOCK = threading.Lock()
_FRASES = {"t": 0, "lista": []}


def _now():
    return dt.datetime.utcnow()


def _norm(s):
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s)).strip()


def frase_do_anuncio(item):
    """Texto pre-preenchido (autofill) do clique para WhatsApp, lido do criativo no Meta."""
    for x in item.get("frase_prepreenchida") or []:
        if "welcome" not in x.get("campo", ""):
            continue
        cr = item.get("criativo_bruto") or {}
        bruto = None
        for caminho in (("object_story_spec", "video_data"), ("object_story_spec", "link_data"),
                        ("asset_feed_spec", "additional_data")):
            o = cr
            for k in caminho:
                o = (o or {}).get(k) if isinstance(o, dict) else None
            if isinstance(o, dict) and o.get("page_welcome_message"):
                bruto = o["page_welcome_message"]
                break
        try:
            j = json.loads(bruto or x.get("texto") or "{}")
            c = (((j.get("text_format") or {}).get("message") or {}).get("autofill_message") or {}).get("content")
            if c:
                return c.strip()
        except Exception:
            m = re.search(r'"autofill_message"\s*:\s*\{\s*"content"\s*:\s*"(.*?)"', bruto or x.get("texto") or "")
            if m:
                return m.group(1).strip()
    return None


def frases_meta():
    """Frases de anuncio lidas no Meta (normalizadas), para a regra de origem do IDM. Cache 10 min."""
    import time as _t
    if _t.time() - _FRASES["t"] < 600:
        return _FRASES["lista"]
    try:
        d = _fw._get_db().collection(COLL_EST).document("frases").get()
        lst = list((d.to_dict() or {}).get("lista") or []) if d.exists else []
        _FRASES["lista"] = [f for f in lst if len(f) >= 20]   # frase curta ("ola") casaria com tudo
    except Exception:
        pass
    _FRASES["t"] = _t.time()
    return _FRASES["lista"]


def eh_frase_de_anuncio(texto):
    t = _norm(texto)
    return bool(t) and any(f and f in t for f in frases_meta())


def _gatilhos_ce():
    import donos as _don
    d = _don._req("GET", "clinic/clinic-settings")
    return ((d or {}).get("data") or {}).get("crm_whatsapp_triggers") or []


_TOLERADO = {"crm_whatsapp_triggers", "crm_contact_form"}   # o CE regrava os ids do formulario de contato a cada save


def _settings_ce():
    import donos as _don
    return ((_don._req("GET", "clinic/clinic-settings") or {}).get("data")) or {}


def _grava_gatilhos(novos):
    """PUT do pacote completo de configuracoes trocando so os gatilhos; confere campo a campo e restaura se algo
    alem dos gatilhos mudou. -> (ok, detalhe)"""
    import donos as _don
    antes = _settings_ce()
    if not antes.get("id"):
        return False, "nao li as configuracoes do CE"
    corpo = dict(antes)
    corpo["crm_whatsapp_triggers"] = novos
    _don._req("PUT", "clinic/clinic-settings", corpo)
    depois = _settings_ce()
    dif = [k for k in set(antes) | set(depois) if antes.get(k) != depois.get(k) and k not in _TOLERADO]
    if dif:
        try:
            _don._req("PUT", "clinic/clinic-settings", antes)
        except Exception:
            pass
        return False, "o CE mudou campos inesperados %s; restaurei" % dif[:5]
    return True, depois.get("crm_whatsapp_triggers") or []


def cria_gatilho(frase, nome_camp, etiqueta_uuid=None):
    """Cria no CE o gatilho de palavra-chave da frase do anuncio: abre oportunidade + etiquetas.
    Funil pela regra de 20/10: frase de reativacao -> REATIVACAO (Respondeu); resto -> LEADS (Entrada)."""
    import abertura as _ab
    kw = re.sub(r"^\s*ol[aá][!,.\s]*", "", frase or "", flags=re.I).strip()[:180] or (frase or "")[:180]
    etapa = _ab.ST_RESPONDEU if _ab._REAT.search(frase or "") else _ab.ST_ENTRADA
    tags = [_ab.TAG["trafego"]] + ([etiqueta_uuid] if etiqueta_uuid else [])
    atuais = _settings_ce().get("crm_whatsapp_triggers") or []
    if any(_norm(x.get("keyword")) and _norm(x.get("keyword")) in _norm(frase) for x in atuais):
        return True, "ja existia"
    ok, r = _grava_gatilhos(atuais + [{"crm_pipeline_stage_id": etapa, "keyword": kw, "type": "keyword", "tags_uuids": tags}])
    if not ok:
        return False, r
    criado = any(_norm(x.get("keyword")) == _norm(kw) for x in r)
    return criado, ("palavra-chave \"%s\"" % kw) if criado else "o CE aceitou mas o gatilho nao apareceu na releitura"


def teste_gatilho():
    """Prova em producao: cria um gatilho de teste, confere, remove e confere de novo."""
    kw = "TESTE IDM %s nao usar" % _now().strftime("%H%M%S")
    atuais = _settings_ce().get("crm_whatsapp_triggers") or []
    import abertura as _ab
    ok1, r1 = _grava_gatilhos(atuais + [{"crm_pipeline_stage_id": _ab.ST_ENTRADA, "keyword": kw, "type": "keyword", "tags_uuids": []}])
    criado = ok1 and any(x.get("keyword") == kw for x in r1)
    limpo = [x for x in (r1 if ok1 else _settings_ce().get("crm_whatsapp_triggers") or []) if x.get("keyword") != kw]
    ok2, r2 = _grava_gatilhos(limpo)
    removido = ok2 and not any(x.get("keyword") == kw for x in r2)
    return {"criou": criado, "removeu": removido, "gatilhos_depois": len(r2) if ok2 else None,
            "iguais_aos_de_antes": ok2 and [x.get("keyword") for x in r2] == [x.get("keyword") for x in atuais],
            "erro": None if (ok1 and ok2) else (r1 if not ok1 else r2)}


def _checa(frase, nome_camp, gatilhos, ativos_por_frase, camp_id, etiqueta_uuid=None):
    """Checklist de 1 frase. -> lista de (ok_bool|None, texto)."""
    import motor_cruzamento as _cruz
    import abertura as _ab
    itens = []
    if not frase:
        itens.append((False, "Frase pré-preenchida: NÃO encontrada no criativo (lead entra sem frase; só o rastreio do TimTim identifica)"))
        return itens
    itens.append((True, "Frase lida no Meta: \"%s\"" % frase[:110]))
    fn = _norm(frase)
    g = [x for x in gatilhos if x.get("type") == "keyword" and _norm(x.get("keyword")) and _norm(x.get("keyword")) in fn]
    if g:
        itens.append((True, "Gatilho no CE: existe (palavra-chave \"%s\")" % g[0].get("keyword")))
    else:
        try:
            ok, det = cria_gatilho(frase, nome_camp, etiqueta_uuid)
        except Exception as e:
            ok, det = False, repr(e)[:120]
        if ok:
            gatilhos.append({"type": "keyword", "keyword": frase})
            itens.append((True, "Gatilho no CE: CRIADO agora (%s), abre oportunidade com etiquetas" % det))
        else:
            itens.append((False, "Gatilho no CE: não existia e NÃO consegui criar (%s). O IDM abre a oportunidade sozinho mesmo assim" % det))
    pago = _cruz._classifica_origem(frase, {}) == "trafego_pago" or bool(_ab._REAT.search(frase)) or eh_frase_de_anuncio(frase)
    itens.append((True if pago else False, "Regra de origem do IDM: %s" % ("reconhece como Tráfego pago" if pago else "NÃO reconhece")))
    outras = sorted(c for c in ativos_por_frase.get(fn, set()) if c != camp_id)
    if outras:
        itens.append((False, "Frase REPETIDA em outra campanha ativa: não dá para saber a campanha pela conversa. Cobrar frase própria do marketing"))
    return itens


def _checa_sem_ce(frase, nome_camp, ativos_por_frase, camp_id):
    itens = [x for x in _checa(frase, nome_camp, [{"type": "keyword", "keyword": frase or "x"}], ativos_por_frase, camp_id) if "Gatilho no CE" not in x[1]]
    itens.append((None, "Gatilho no CE: não consegui ler agora (Senha IDM); confiro na próxima rodada"))
    return itens


def _prepara_campanha(nome_camp, frase):
    """Etiqueta de servico no CE + registro em escuta_campanhas com a frase do Meta."""
    import abertura as _ab
    db = _fw._get_db()
    ref = db.collection("escuta_campanhas").document(_ab.chave_campanha(nome_camp))
    s = ref.get()
    d = (s.to_dict() or {}) if s.exists else {}
    upd = {"nome": nome_camp, "fonte_frase": "meta"}
    if frase:
        upd["frase"] = frase[:200]
    if not s.exists:
        upd.update({"tipo": "remarketing" if re.search(r"rmkt|reativa", nome_camp or "", re.I) else "captacao",
                    "visto_em": _now().isoformat() + "Z"})
    rot = d.get("etiqueta_servico")
    if not d.get("etiqueta_uuid"):
        try:
            uid, rot = _ab._servico(frase or "", nome_camp)
            if uid:
                upd.update({"etiqueta_uuid": uid, "etiqueta_servico": rot})
        except Exception as e:
            rot = None
            print("[meta_monitor] etiqueta:", repr(e)[:120], flush=True)
    ref.set(upd, merge=True)
    return rot


def _envia(txt):
    try:
        import diario as _d
        r = _d.enviar(txt)
        ST["avisos"] += 1
        return r
    except Exception as e:
        ST["erro"] = "envio: " + repr(e)[:120]


def _confere_primeiro_lead(db):
    """Para anuncio avisado e ainda sem 1o lead conferido: acha o 1o lead no TimTim e confere a abertura."""
    import motor_cruzamento as _cruz
    pend = db.collection(COLL_AD).where("pendente_primeiro_lead", "==", True).stream()
    for p in pend:
        a = p.to_dict() or {}
        try:
            evs = list(db.collection("escuta_tintim").where("payload.lead.ad.ad_id", "==", a.get("ad_id")).limit(30).stream())
        except Exception:
            continue
        leads = []
        for e in evs:
            x = e.to_dict() or {}
            l = (x.get("payload") or {}).get("lead") or {}
            if (l.get("created_isoformat") or "") >= (a.get("avisado_em_local") or "9999"):
                leads.append((l.get("created_isoformat"), l.get("phone"), l.get("name")))
        if not leads:
            continue
        leads.sort()
        quando, fone, nome = leads[0]
        try:
            ch = dt.datetime.fromisoformat(quando)
            if (dt.datetime.now(ch.tzinfo) - ch).total_seconds() < 15 * 60:
                continue   # da 15 min para a abertura acontecer antes de conferir
        except Exception:
            pass
        f10 = _cruz._fone(fone)
        ab = db.collection("escuta_abertura").document(f10).get()
        abd = ab.to_dict() if ab.exists else {}
        ok_opp = bool(abd.get("opp"))
        txt = ("🔎 Jarbas · 1º lead do anúncio novo\nAnúncio: %s\nLead: %s\n%s Rastreio do TimTim: reconheceu o anúncio\n%s Oportunidade: %s"
               % (a.get("anuncio"), nome or "sem nome", "✅", "✅" if ok_opp else "❌",
                  "aberta com orçamento provisório e etiquetas" if ok_opp else "NÃO aberta ainda (o vigia de conciliação vai cobrar)"))
        _envia(txt)
        p.reference.set({"pendente_primeiro_lead": False, "primeiro_lead": {"quando": quando, "opp": ok_opp}}, merge=True)


def rodar(motivo="poll"):
    if not _LOCK.acquire(blocking=False):
        return {"ok": True, "skip": "ja rodando"}
    try:
        ST["ultima"] = _now().isoformat() + "Z"
        r = _meta.anuncios(bruto=True)
        if not r.get("ok"):
            ST.update({"ok": False, "erro": str(r.get("erro") or r)[:300]})
            return dict(ST)
        db = _fw._get_db()
        est_ref = db.collection(COLL_EST).document("estado")
        est = est_ref.get().to_dict() or {}
        base = not est.get("linha_base_em")
        camps = {c["id"]: c for c in r.get("campanhas") or []}
        anuncios = r.get("anuncios") or []
        # frases dos anuncios ATIVOS por campanha (para repeticao) e lista para a regra do IDM
        ativos_por_frase, todas = {}, set()
        for a in anuncios:
            a["_frase"] = frase_do_anuncio(a)
            if a["_frase"] and len(_norm(a["_frase"])) >= 20:
                todas.add(_norm(a["_frase"]))
                if a.get("status_efetivo") == "ACTIVE":
                    ativos_por_frase.setdefault(_norm(a["_frase"]), set()).add(a.get("campanha_id"))
        db.collection(COLL_EST).document("frases").set({"lista": sorted(todas), "atualizado_em": _now().isoformat() + "Z"})
        _FRASES["t"] = 0
        eventos = {}
        for a in anuncios:
            ref = db.collection(COLL_AD).document(str(a["ad_id"]))
            s = ref.get()
            prev = (s.to_dict() or {}) if s.exists else None
            c = camps.get(a.get("campanha_id")) or {}
            doc = {"ad_id": a["ad_id"], "anuncio": a.get("anuncio"), "campanha_id": a.get("campanha_id"),
                   "campanha": c.get("name"), "status_efetivo": a.get("status_efetivo"), "criado_em": a.get("criado_em"),
                   "frase": a["_frase"], "gasto_total": a.get("gasto_total"), "visto_em": _now().isoformat() + "Z"}
            tipo = None
            if not base:
                if prev is None:
                    tipo = "criado"
                elif prev.get("status_efetivo") != "ACTIVE" and a.get("status_efetivo") == "ACTIVE":
                    tipo = "entrou_no_ar"
                if prev and prev.get("frase") and a["_frase"] and _norm(prev["frase"]) != _norm(a["_frase"]):
                    tipo = tipo or "frase_mudou"
            if tipo:
                eventos.setdefault(a.get("campanha_id"), []).append((tipo, a, c))
                doc.update({"pendente_primeiro_lead": True,
                            "avisado_em_local": (_now() - dt.timedelta(hours=3)).isoformat(timespec="seconds") + "-03:00"})
            ref.set(doc, merge=True)
        ST.update({"anuncios": len(anuncios), "ativos": sum(1 for a in anuncios if a.get("status_efetivo") == "ACTIVE")})
        # frase oficial de cada campanha = a do Meta (preferindo anuncio ativo); atualiza o registro de campanhas
        try:
            import abertura as _ab
            por_camp = {}
            for a in anuncios:
                if a["_frase"]:
                    por_camp.setdefault(a.get("campanha_id"), []).append((a.get("status_efetivo") == "ACTIVE", a["_frase"]))
            for cid, lst in por_camp.items():
                c = camps.get(cid) or {}
                lst.sort(key=lambda x: not x[0])
                ref = db.collection("escuta_campanhas").document(_ab.chave_campanha(c.get("name")))
                s0 = ref.get()
                if c.get("effective_status") == "ACTIVE":
                    _prepara_campanha(c.get("name"), lst[0][1])
                elif s0.exists and (s0.to_dict() or {}).get("frase") != lst[0][1][:200]:
                    ref.set({"frase": lst[0][1][:200], "fonte_frase": "meta"}, merge=True)
        except Exception as e:
            print("[meta_monitor] frase das campanhas:", repr(e)[:120], flush=True)
        if base:
            est_ref.set({"linha_base_em": _now().isoformat() + "Z", "anuncios": len(anuncios)}, merge=True)
            ST.update({"ok": True, "erro": None, "linha_base": True})
            return dict(ST)
        if eventos:
            try:
                gatilhos = _gatilhos_ce()
                g_ok = True
            except Exception as e:
                gatilhos, g_ok = [], False
                print("[meta_monitor] gatilhos CE:", repr(e)[:120], flush=True)
            NOMES = {"criado": "Anúncio CRIADO", "entrou_no_ar": "Anúncio ENTROU NO AR", "frase_mudou": "Frase do anúncio MUDOU"}
            for cid, evs in eventos.items():
                c = evs[0][2]
                linhas = ["📣 Jarbas · Meta: novidade na campanha", "Campanha: %s (%s)" % (c.get("name"), c.get("effective_status"))]
                for tipo, a, _c in evs:
                    rot = _prepara_campanha(c.get("name"), a["_frase"])
                    try:
                        import abertura as _ab
                        _et = ((db.collection("escuta_campanhas").document(_ab.chave_campanha(c.get("name"))).get().to_dict()) or {}).get("etiqueta_uuid")
                    except Exception:
                        _et = None
                    linhas.append("")
                    linhas.append("%s: %s" % (NOMES[tipo], a.get("anuncio")))
                    linhas.append("Criado no Meta em %s · status %s · gasto até agora R$ %.2f"
                                  % ((a.get("criado_em") or "")[:10], a.get("status_efetivo"), a.get("gasto_total") or 0))
                    for ok, t in _checa(a["_frase"], c.get("name"), gatilhos, ativos_por_frase, cid, _et if g_ok else None) if g_ok else _checa_sem_ce(a["_frase"], c.get("name"), ativos_por_frase, cid):
                        linhas.append("%s %s" % ("✅" if ok else ("❌" if ok is False else "⚠️"), t))
                    linhas.append("✅ Etiqueta de serviço no CE: %s" % (rot or "a definir pela frase"))
                linhas.append("")
                linhas.append("Quando chegar o 1º lead eu confiro TimTim, oportunidade e etiquetas e te aviso.")
                _envia("\n".join(linhas))
                ST["eventos"] += len(evs)
        _confere_primeiro_lead(db)
        ST.update({"ok": True, "erro": None, "linha_base": False})
        return dict(ST)
    except Exception as e:
        ST.update({"ok": False, "erro": repr(e)[:300]})
        print("[meta_monitor] erro:", repr(e)[:200], flush=True)
        return dict(ST)
    finally:
        _LOCK.release()


def status():
    return dict(ST)
