"""Leitura do Meta Ads (Graph API) com o token do usuario do sistema 'Jarbas IDM'.
So leitura (ads_read). Token vem da env META_TOKEN; nunca aparece em resposta/log.
"""
import os, json, datetime as dt, urllib.request, urllib.parse

GRAPH = "https://graph.facebook.com/v21.0"
ACT = os.environ.get("META_AD_ACCOUNT", "act_371552207513376")

def _tok():
    return os.environ.get("META_TOKEN", "").strip()

def _get(path, params):
    params = dict(params); params["access_token"] = _tok()
    url = "%s/%s?%s" % (GRAPH, path, urllib.parse.urlencode(params))
    req = urllib.request.Request(url, headers={"User-Agent": "idm-backend/1.0"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read().decode("utf-8"))

def _acoes(lst, tipo):
    for a in lst or []:
        if a.get("action_type") == tipo:
            try: return int(float(a.get("value") or 0))
            except Exception: return 0
    return 0

def insights_por_campanha(desde, ate):
    """Gasto e contatos por campanha no intervalo (datas 'YYYY-MM-DD', inclusive)."""
    j = _get("%s/insights" % ACT, {
        "level": "campaign",
        "fields": "campaign_id,campaign_name,spend,impressions,reach,actions",
        "time_range": json.dumps({"since": desde, "until": ate}),
        "limit": 100,
    })
    out = []
    for row in j.get("data", []):
        out.append({
            "campanha_id": row.get("campaign_id"),
            "campanha": row.get("campaign_name"),
            "gasto": round(float(row.get("spend") or 0), 2),
            "impressoes": int(row.get("impressions") or 0),
            "alcance": int(row.get("reach") or 0),
            "conversas_iniciadas": _acoes(row.get("actions"), "onsite_conversion.total_messaging_connection"),
            "novos_contatos": _acoes(row.get("actions"), "onsite_conversion.messaging_first_reply"),
        })
    return out

def status():
    if not _tok():
        return {"ok": False, "erro": "META_TOKEN ausente no ambiente"}
    hoje = dt.date.today()
    ontem = hoje - dt.timedelta(days=1)
    try:
        conta = _get(ACT, {"fields": "name,account_status,currency"})
        campanhas = insights_por_campanha(ontem.isoformat(), hoje.isoformat())
        return {"ok": True, "conta": conta.get("name"), "moeda": conta.get("currency"),
                "periodo": {"de": ontem.isoformat(), "ate": hoje.isoformat()},
                "gasto_total": round(sum(c["gasto"] for c in campanhas), 2),
                "campanhas": campanhas}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")[:600]
        try: body = json.loads(body).get("error", {})
        except Exception: pass
        if isinstance(body, dict): body.pop("fbtrace_id", None)
        return {"ok": False, "http": e.code, "erro": body}
    except Exception as e:
        return {"ok": False, "erro": str(e)[:300]}

def insights_por_dia(desde, ate):
    """Gasto e novos contatos por campanha POR DIA (painel vivo do marketing)."""
    out, after = [], None
    for _ in range(20):
        p = {"level": "campaign", "time_increment": 1, "fields": "campaign_name,spend,actions",
             "time_range": json.dumps({"since": desde, "until": ate}), "limit": 500}
        if after:
            p["after"] = after
        j = _get("%s/insights" % ACT, p)
        for row in j.get("data", []):
            out.append({"dia": row.get("date_start"), "campanha": row.get("campaign_name"),
                        "gasto": round(float(row.get("spend") or 0), 2),
                        "novos_contatos": _acoes(row.get("actions"), "onsite_conversion.messaging_first_reply")})
        after = ((j.get("paging") or {}).get("cursors") or {}).get("after") if (j.get("paging") or {}).get("next") else None
        if not after:
            break
    return out

# --- 28/11/2026: leitor de anuncios (so leitura). Base do monitor de campanhas do Meta. ---
def _pagina(path, params):
    out, p = [], dict(params)
    while True:
        j = _get(path, p)
        out += j.get("data", [])
        nxt = (j.get("paging") or {}).get("cursors", {}).get("after")
        if not nxt or not (j.get("paging") or {}).get("next"):
            return out
        p["after"] = nxt

def _frase_do_criativo(cr):
    """Procura a mensagem pre-preenchida do clique para WhatsApp em todos os lugares onde o Meta guarda."""
    achados = []
    def anda(o, cam):
        if isinstance(o, dict):
            for k, v in o.items():
                kl = k.lower()
                if isinstance(v, str) and v.strip() and ("welcome" in kl or "prefill" in kl or "message_template" in kl
                                                        or kl in ("text", "message", "autofill_message", "ice_breakers")):
                    if "welcome" in cam or "whatsapp" in cam or "message" in kl or "prefill" in kl or "autofill" in kl:
                        achados.append({"campo": cam + "." + k, "texto": v[:300]})
                anda(v, cam + "." + k)
        elif isinstance(o, list):
            for i, v in enumerate(o):
                anda(v, "%s[%d]" % (cam, i))
    anda(cr or {}, "creative")
    return achados

def anuncios(campanha_id=None, bruto=False):
    if not _tok():
        return {"ok": False, "erro": "META_TOKEN ausente no ambiente"}
    try:
        base = campanha_id or ACT
        camps = _pagina("%s/campaigns" % ACT, {"fields": "id,name,status,effective_status,created_time,start_time,stop_time,updated_time,objective,daily_budget,lifetime_budget", "limit": 100}) if not campanha_id else [_get(campanha_id, {"fields": "id,name,status,effective_status,created_time,start_time,stop_time,updated_time,objective,daily_budget"})]
        ads = _pagina("%s/ads" % base, {"fields": "id,name,status,effective_status,configured_status,created_time,updated_time,campaign_id,adset_id,adset{name,effective_status,destination_type,promoted_object},creative{id,name,object_story_spec,asset_feed_spec,call_to_action_type,object_type}", "limit": 100})
        ins = _pagina("%s/insights" % base, {"level": "ad", "date_preset": "maximum", "fields": "ad_id,spend,impressions,clicks,inline_link_clicks,actions,date_start,date_stop", "limit": 200})
        im = {r.get("ad_id"): r for r in ins}
        saida = []
        for a in ads:
            r = im.get(a.get("id")) or {}
            cr = a.get("creative") or {}
            item = {"ad_id": a.get("id"), "anuncio": a.get("name"), "campanha_id": a.get("campaign_id"),
                    "status": a.get("status"), "status_efetivo": a.get("effective_status"),
                    "criado_em": a.get("created_time"), "atualizado_em": a.get("updated_time"),
                    "conjunto": (a.get("adset") or {}).get("name"), "destino": (a.get("adset") or {}).get("destination_type"),
                    "gasto_total": round(float(r.get("spend") or 0), 2), "impressoes": int(r.get("impressions") or 0),
                    "cliques": int(r.get("clicks") or 0),
                    "conversas_iniciadas": _acoes(r.get("actions"), "onsite_conversion.total_messaging_connection"),
                    "primeiro_dia": r.get("date_start"), "ultimo_dia": r.get("date_stop"),
                    "frase_prepreenchida": _frase_do_criativo(cr)}
            if bruto:
                item["criativo_bruto"] = cr
            saida.append(item)
        return {"ok": True, "campanhas": camps, "anuncios": saida}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")[:800]
        try: body = json.loads(body).get("error", {})
        except Exception: pass
        if isinstance(body, dict): body.pop("fbtrace_id", None)
        return {"ok": False, "http": e.code, "erro": body}
    except Exception as e:
        return {"ok": False, "erro": str(e)[:300]}

# --- 28/11/2026: levantamento (so leitura) dos conjuntos de dados (pixel/dataset) para a devolucao de venda ---
def datasets():
    if not _tok():
        return {"ok": False, "erro": "META_TOKEN ausente no ambiente"}
    out = {}
    for nome, path, campos in (
        ("conta_pixels", "%s/adspixels" % ACT, "id,name,creation_time,last_fired_time,is_unavailable,data_use_setting,owner_business"),
        ("eu", "me", "id,name"),
    ):
        try:
            out[nome] = _get(path, {"fields": campos, "limit": 50})
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")[:600]
            try: body = json.loads(body).get("error", {})
            except Exception: pass
            if isinstance(body, dict): body.pop("fbtrace_id", None)
            out[nome] = {"erro_http": e.code, "erro": body}
        except Exception as e:
            out[nome] = {"erro": str(e)[:300]}
    try:
        out["permissoes"] = _get("me/permissions", {})
    except Exception as e:
        out["permissoes"] = {"erro": str(e)[:200]}
    return {"ok": True, **out}
