# -*- coding: utf-8 -*-
"""
IDM Backend — serviço único (FastAPI):
  - POLL agendado (a cada POLL_MINUTES, padrão 15) → run_motor → cache + Firestore (se houver)
  - WEBHOOK do Clinic Expert → roda na hora (tempo real)
  - /painel  → página web (HTTP Basic Auth) com a FILA DE PRIORIDADE ao vivo
  - /fila.json → mesma fila em JSON (Basic Auth)
  - /health  → status público
Segurança: /painel e /fila.json exigem usuário+senha (PANEL_USER / PANEL_PASS).
Dado de paciente só aparece atrás dessa autenticação.
"""
import os, hmac, threading, secrets, html, datetime as dt
from fastapi import FastAPI, Request, Header, HTTPException, Depends
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from apscheduler.schedulers.background import BackgroundScheduler

from motor_fila import run_motor, FECHADO
from firebase_writer import push_fila
from diag import router as diag_router

POLL_MINUTES = int(os.environ.get("POLL_MINUTES", "15"))
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
PANEL_USER = os.environ.get("PANEL_USER", "")
PANEL_PASS = os.environ.get("PANEL_PASS", "")
PANEL_TOKEN = os.environ.get("PANEL_TOKEN", "")  # link secreto (1 toque, celular/desktop)

app = FastAPI(title="IDM Backend", version="1.1")
app.include_router(diag_router)
security = HTTPBasic()
_lock = threading.Lock()
_last = {"result": None, "quando": None}

def _rodar(motivo: str):
    if not _lock.acquire(blocking=False):
        return {"status": "busy"}
    try:
        res = run_motor()
        _last["result"] = res
        _last["quando"] = dt.datetime.now().isoformat(timespec="seconds")
        ok = push_fila(res)  # grava no Firestore se as credenciais existirem; senão ignora
        print(f"[run] ({motivo}) {res['total_leads_pipeline']} leads | {res['resumo']} | firestore={ok}")
        return {"status": "ok", "total": res["total_leads_pipeline"], "resumo": res["resumo"]}
    finally:
        _lock.release()

def _vigia_cracha():
    try:
        import firebase_writer as _fw
        _fw.atualizar_alerta_cracha()
    except Exception as e:
        print("[cracha] vigia erro:", e)

@app.on_event("startup")
def _painel_mkt_laco():
    try:
        import painel_mkt as _pm
        _pm.iniciar_laco()
    except Exception as e:
        print("[painel_mkt] laco nao iniciou: %r" % e, flush=True)

@app.on_event("startup")
def _carregar_termometro_do_firestore():
    try:
        import firebase_writer as _fw
        db = _fw._get_db()
        if not db:
            return
        try:
            _carregar_memoria_termometro(db)   # 30/10: memoria persistida (so reclassifica mudanca/novo)
        except Exception as _em:
            print("[termometro] memoria:", _em, flush=True)
        d = db.collection(os.environ.get("TERM_COLL", "escuta_termometro")).document("atual").get()
        if not d.exists:
            return
        res = d.to_dict() or {}
        if _TERM.get("result"):
            return  # ja classificou algo neste processo; nao sobrescreve
        _TERM["result"] = res
        _TERM["quando"] = res.get("gerado_em")
        n = 0
        # NAO semeia _TERM_CACHE: as chaves antigas (lt='') nao casavam com o universo novo
        # e entupiam o orcamento de classificacao (pendente travava). O cache reconstroi ao vivo.
        print("[termometro] resultado carregado do firestore (cache NAO semeado de proposito)", flush=True)
    except Exception as e:
        print("[termometro] load firestore erro:", e, flush=True)


def _carregar_universo_firestore():
    try:
        import firebase_writer as _fw
        db = _fw._get_db()
        if not db:
            return
        d = db.collection(os.environ.get("ESCUTA_ORFAOS_COLL", "escuta_orfaos")).document("universo").get()
        if not d.exists:
            return
        data = d.to_dict() or {}
        u = data.get("universo") or []
        if not u:
            return
        cur = dict(_last_cruz.get("result") or {})
        if not cur.get("universo"):
            cur["universo"] = u
            cur.setdefault("origem", data.get("origem") or {})
            _last_cruz["result"] = cur
            _last_cruz["quando"] = _last_cruz.get("quando") or data.get("gerado_em")
            print("[cruzamento] universo carregado do firestore: %d" % len(u), flush=True)
    except Exception as e:
        print("[cruzamento] load universo erro:", e, flush=True)


def _startup():
    sched = BackgroundScheduler(timezone="America/Sao_Paulo")
    sched.add_job(lambda: _rodar("poll"), "interval", minutes=POLL_MINUTES)
    sched.add_job(_vigia_cracha, "interval", minutes=30)
    sched.add_job(lambda: _rodar_cruzamento("poll"), "interval", minutes=5)
    sched.add_job(lambda: _rodar_termometro("poll"), "interval", minutes=5)
    try:
        _vigia_cracha()
    except Exception:
        pass
    sched.start()
    try:
        threading.Thread(target=_rodar_cruzamento, args=("startup",), daemon=True).start()
    except Exception:
        pass
    try:
        threading.Timer(5, _carregar_termometro_do_firestore).start()
        threading.Timer(8, _carregar_universo_firestore).start()
        threading.Timer(25, lambda: _rodar_termometro("startup")).start()
    except Exception:
        pass
    print(f"[startup] poll {POLL_MINUTES}min; vigia cracha 30min; cruzamento 15min")

def _auth(cred: HTTPBasicCredentials = Depends(security)):
    ok_u = PANEL_USER and hmac.compare_digest(cred.username, PANEL_USER)
    ok_p = PANEL_PASS and hmac.compare_digest(cred.password, PANEL_PASS)
    if not (ok_u and ok_p):
        raise HTTPException(status_code=401, detail="unauthorized",
                            headers={"WWW-Authenticate": "Basic"})
    return True

def _get_result():
    if _last["result"] is None:
        _rodar("primeira-carga")
    return _last["result"], _last["quando"]

@app.get("/health")
def health():
    return {"status": "up", "poll_minutes": POLL_MINUTES,
            "tem_fila": _last["result"] is not None, "ultima_rodada": _last["quando"]}

@app.post("/run")
def run_now(x_idm_secret: str = Header(default="")):
    if not WEBHOOK_SECRET or not hmac.compare_digest(x_idm_secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=401, detail="unauthorized")
    return _rodar("manual")

@app.post("/webhook/clinic-expert")
async def webhook(request: Request, x_idm_secret: str = Header(default="")):
    if not WEBHOOK_SECRET or not hmac.compare_digest(x_idm_secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=401, detail="unauthorized")
    body = await request.json()
    evento = (body.get("event") or body.get("type") or "").lower()
    if any(k in evento for k in ("patient", "booking", "opportunity", "lead", "crm", "message", "chat", "conversation", "ticket")):
        threading.Thread(target=_rodar_cruzamento, args=("webhook",), daemon=True).start()
        return {"ok": True, "acionado": True, "detalhe": _rodar(f"webhook:{evento}")}
    return {"ok": True, "acionado": False, "evento": evento}


_WH_LAST = {}  # ultimo webhook CRM recebido (memoria) - debug

@app.post("/webhook/ce-crm")
async def webhook_ce_crm(request: Request):
    # Evento de CRM do Clinic Expert (crm_opportunity.created).
    # O payload NAO traz telefone (so uuid da oportunidade + paciente{uuid,name} + etapa/status);
    # confirmado em 29/10/2026 com lead real. Por isso NAO extraimos telefone aqui: a acao correta
    # e disparar um REFRESH do cruzamento (debounce 60s), que re-busca a API interna ja com o lead
    # novo + telefone e re-classifica. Nunca destrutivo; nao exige segredo; nao altera a logica
    # travada (apenas chama a mesma pipeline _rodar_cruzamento que o poll ja usa).
    import json as _j, time as _t
    try:
        body = await request.json()
    except Exception:
        body = {}
    evt = (body.get("type") or body.get("event") or "").lower()
    res = body.get("resource") or body.get("data") or body
    if not isinstance(res, dict):
        res = {}
    pz = res.get("pipeline")
    pipe = (pz.get("name") if isinstance(pz, dict) else pz) or res.get("pipeline_name") or ""
    sz = res.get("stage")
    stage = (sz.get("name") if isinstance(sz, dict) else sz) or ""
    status = (sz.get("status") if isinstance(sz, dict) else None) or res.get("status") or ""
    try:
        print("[wh-crm] evt=%s pipe=%s stage=%s status=%s" % (evt, pipe, stage, status), flush=True)
    except Exception:
        pass
    global _WH_LAST
    _WH_LAST = {"recebido_em": dt.datetime.utcnow().isoformat() + "Z", "evt": evt,
                "pipe": pipe, "stage": stage, "status": status, "payload": body}
    acionou = False
    if evt.startswith("crm_opportunity") or evt.startswith("sale."):
        now = _t.time()
        if now - _LAST_TICK.get("wh", 0.0) > 60:
            _LAST_TICK["wh"] = now
            threading.Thread(target=_rodar_cruzamento, args=("webhook-crm",), daemon=True).start()
            acionou = True
    return {"ok": True, "evt": evt, "pipe": pipe, "stage": stage, "acionou_refresh": acionou}

# ---------------- TimTim (webhook da conta do Instituto) ----------------
# Receptor do webhook oficial do TimTim (lead.create / lead.update / lead_source.update /
# message.create). Fase 1 (29/10/2026): so GRAVA o payload bruto no Firestore, colecao
# escuta_tintim, 1 doc por evento — nenhum processamento ainda (o coletor unico le daqui).
# Auth: o TimTim nao assina requisicoes -> segredo vai na URL (?k=TINTIM_WEBHOOK_KEY).
# Sempre responde 200 quando o segredo bate, mesmo se o Firestore falhar (o TimTim desativa
# o webhook sozinho em erro HTTP); a falha fica em _TT_STATS para o /webhook/tintim/status.
TINTIM_WEBHOOK_KEY = os.environ.get("TINTIM_WEBHOOK_KEY", "")
_TT_STATS = {"recebidos": 0, "gravados": 0, "erro_grava": 0, "nao_autorizado": 0,
             "ultimo_em": None, "ultimo_evt": None, "ultimo_erro": None, "por_evento": {}}

def _tt_doc_id(evt, body):
    import hashlib as _h
    ph = str(body.get("phone") or (body.get("lead") or {}).get("phone") or "")
    mid = str(body.get("message_id") or "")
    base = "%s|%s|%s|%s" % (evt, ph, mid, body.get("updated_isoformat") or body.get("updated") or "")
    return dt.datetime.utcnow().strftime("%Y%m%d%H%M%S") + "_" + _h.sha1(base.encode()).hexdigest()[:10]

@app.post("/webhook/tintim")
async def webhook_tintim(request: Request, k: str = ""):
    if not TINTIM_WEBHOOK_KEY or not hmac.compare_digest(k or "", TINTIM_WEBHOOK_KEY):
        _TT_STATS["nao_autorizado"] += 1
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        body = await request.json()
    except Exception:
        body = {"_raw": (await request.body())[:4000].decode("utf-8", "ignore")}
    if not isinstance(body, dict):
        body = {"_raw": body}
    evt = str(body.get("event_type") or "").lower() or "desconhecido"
    _TT_STATS["recebidos"] += 1
    _TT_STATS["ultimo_em"] = dt.datetime.utcnow().isoformat() + "Z"
    _TT_STATS["ultimo_evt"] = evt
    _TT_STATS["por_evento"][evt] = _TT_STATS["por_evento"].get(evt, 0) + 1
    try:
        db = _fw._get_db()
        if db is None:
            raise RuntimeError("firestore indisponivel")
        coll = os.environ.get("ESCUTA_TINTIM_COLL", "escuta_tintim")
        doc = {"evento": evt, "recebido_em": _TT_STATS["ultimo_em"],
               "phone": body.get("phone") or (body.get("lead") or {}).get("phone"),
               "payload": body}
        db.collection(coll).document(_tt_doc_id(evt, body)).set(doc)
        _TT_STATS["gravados"] += 1
        try:
            import abertura as _abert
            _abert.hook_tintim(evt, body)
        except Exception as _eab:
            print("[abertura] hook tintim:", repr(_eab)[:120], flush=True)
    except Exception as e:
        _TT_STATS["erro_grava"] += 1
        _TT_STATS["ultimo_erro"] = str(e)[:200]
        print("[tintim] erro ao gravar:", e, flush=True)
    try:
        print("[tintim] evt=%s phone=%s" % (evt, (body.get("phone") or "")[-4:]), flush=True)
    except Exception:
        pass
    return {"ok": True, "evento": evt}

# ---------------- Meta Ads (token do usuario do sistema, so leitura) ----------------
import meta_ads as _meta

@app.get("/meta_anuncios")
def meta_anuncios(k: str = "", campanha: str = "", bruto: int = 0):
    """So leitura: campanhas e anuncios do Meta (status real, criacao, gasto, frase pre-preenchida). Protegido por chave."""
    if not TINTIM_WEBHOOK_KEY or k != TINTIM_WEBHOOK_KEY:
        raise HTTPException(status_code=401, detail="nao autorizado")
    return _meta.anuncios(campanha or None, bool(bruto))

@app.get("/meta_datasets")
def meta_datasets(k: str = ""):
    """So leitura: conjuntos de dados (pixel/dataset) visiveis ao token do IDM. Protegido por chave."""
    if not TINTIM_WEBHOOK_KEY or k != TINTIM_WEBHOOK_KEY:
        raise HTTPException(status_code=401, detail="nao autorizado")
    return _meta.datasets()

@app.get("/meta_status")
def meta_status():
    return _meta.status()

import tintim_api as _tt

@app.get("/tintim_status")
def tintim_status():
    return _tt.status()

@app.get("/webhook/tintim/status")
def webhook_tintim_status():
    return {"configurado": bool(TINTIM_WEBHOOK_KEY), **_TT_STATS}

@app.get("/webhook/ce-crm/last/{token}")
def webhook_ce_crm_last(token: str):
    if not PANEL_TOKEN or not hmac.compare_digest(token, PANEL_TOKEN):
        raise HTTPException(status_code=404, detail="not found")
    return _WH_LAST or {"vazio": True}


@app.get("/fila.json")
def fila_json(_: bool = Depends(_auth)):
    res, quando = _get_result()
    return JSONResponse({"ultima_rodada": quando, **(res or {})})

@app.get("/painel", response_class=HTMLResponse)
def painel(_: bool = Depends(_auth)):
    res, quando = _get_result()
    return HTMLResponse(_build_html(res, quando))

@app.get("/p/{token}", response_class=HTMLResponse)
def painel_link(token: str):
    # Link secreto (capability URL): 1 toque no celular, sem caixa de senha.
    if not PANEL_TOKEN or not hmac.compare_digest(token, PANEL_TOKEN):
        raise HTTPException(status_code=404, detail="not found")
    res, quando = _get_result()
    return HTMLResponse(_build_html(res, quando))

@app.get("/p/{token}/fila.json")
def fila_link(token: str):
    if not PANEL_TOKEN or not hmac.compare_digest(token, PANEL_TOKEN):
        raise HTTPException(status_code=404, detail="not found")
    res, quando = _get_result()
    return JSONResponse({"ultima_rodada": quando, **(res or {})})

# -------------------------- render do painel --------------------------
def _acao(flags):
    for x in flags:
        if x.startswith("ERRO"): return "Corrigir cadastro + qualificar"
        if "compareceu/faltou" in x: return "Reagendar — faltou e sem novo horário"
        if "sem avaliação agendada" in x: return "Puxar avaliação (lead parado)"
        if x.startswith("RESGATE"): return "Reengajar (esfriou)"
        if x.startswith("OK"): return "Confirmar presença"
    return "—"

def _build_html(res, quando):
    if not res:
        return "<h1>Sem dados ainda. Recarregue em alguns segundos.</h1>"
    r = res.get("resumo", {})
    fila = res.get("fila", [])
    from collections import Counter
    etapas = Counter(L["etapa"] for L in fila)
    acion = [L for L in fila if L["stage"] not in FECHADO
             and any(("AGIR" in x or "ERRO" in x or "RESGATE" in x) for x in L["flags"])][:30]
    def esc(s): return html.escape(str(s if s is not None else ""))
    rows = ""
    for i, L in enumerate(acion, 1):
        cls = "hot" if L["etapa"] in ("Qualificação", "Agendamento") else "warm"
        err = ' <span class="tag err">cadastro</span>' if any("ERRO" in x for x in L["flags"]) else ""
        tel = esc(L.get("telefone") or "")
        rows += (f"<tr><td class=rk>{i}</td>"
                 f"<td><b>{esc(L.get('nome'))}</b>{err}<div class=tel>{tel}</div></td>"
                 f"<td><span class='pill {cls}'>{esc(L['etapa'])}</span></td>"
                 f"<td class=mut>{esc(L.get('vendedor') or '—')}</td>"
                 f"<td>{esc(_acao(L['flags']))}</td></tr>")
    ordem = ["Entrada","Qualificação","Agendamento","No-Show","Reagendamento","Orçamento",
             "Recuperação N1","Recuperação N2","Recuperação N3","Ganho - Novo Cliente","Desqualificado","Perdido"]
    mx = max(etapas.values()) if etapas else 1
    bars = ""
    for e in ordem:
        n = etapas.get(e, 0)
        if not n: continue
        w = max(int(n/mx*100), 3)
        col = "#b23a2e" if e in ("Recuperação N3","Perdido","Desqualificado") else ("#1e7d4f" if e=="Ganho - Novo Cliente" else "#b7892f")
        bars += (f"<div class=brow><div class=blab>{esc(e)}</div>"
                 f"<div class=btrack><div class=bfill style='width:{w}%;background:{col}'></div></div>"
                 f"<div class=bval>{n}</div></div>")
    return f"""<!doctype html><html lang=pt-BR><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<meta http-equiv=refresh content="300">
<title>IDM · Fila de Prioridade</title>
<style>
:root{{--ink:#1c1c20;--mut:#6b6b73;--line:#e6e2d9;--gold:#b7892f;--bg:#faf8f4;--hot:#c23b2a;--hotb:#fbe6e2;--warm:#b07d14;--warmb:#fbf1d8;--red:#b23a2e;--redb:#f8e7e4}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:-apple-system,"Helvetica Neue",Arial,sans-serif;color:var(--ink);background:#fff;padding:16px;max-width:1100px;margin:0 auto}}
.head{{display:flex;justify-content:space-between;align-items:flex-end;border-bottom:2px solid var(--gold);padding-bottom:8px;margin-bottom:12px;flex-wrap:wrap;gap:6px}}
.name{{font-family:Georgia,serif;font-size:22px}}.sub{{font-size:11px;color:var(--gold);letter-spacing:2px;text-transform:uppercase}}
.meta{{font-size:11px;color:var(--mut);text-align:right}}
.kpis{{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}}
.kpi{{flex:1;min-width:120px;background:var(--bg);border:1px solid var(--line);border-top:3px solid var(--gold);border-radius:5px;padding:8px 12px}}
.kpi.alert{{border-top-color:var(--red);background:var(--redb)}}
.kpi .v{{font-size:22px;font-weight:700}}.kpi.alert .v{{color:var(--red)}}.kpi .l{{font-size:10px;color:var(--mut);text-transform:uppercase}}
h2{{font-size:12px;text-transform:uppercase;letter-spacing:1px;color:var(--gold);margin:16px 0 8px;border-bottom:1px solid var(--line);padding-bottom:4px}}
table{{width:100%;border-collapse:collapse}}
th{{text-align:left;font-size:10px;text-transform:uppercase;color:var(--mut);border-bottom:1.5px solid var(--ink);padding:6px}}
td{{padding:7px 6px;border-bottom:1px solid var(--line);vertical-align:middle;font-size:13px}}
tr:nth-child(even) td{{background:#fcfbf8}}
.rk{{font-family:Georgia,serif;font-weight:700;color:var(--gold);width:26px;text-align:center}}
.tel{{color:var(--mut);font-size:11px}}.mut{{color:var(--mut)}}
.pill{{font-size:11px;font-weight:700;padding:2px 8px;border-radius:20px;white-space:nowrap}}
.hot{{background:var(--hotb);color:var(--hot)}}.warm{{background:var(--warmb);color:var(--warm)}}
.tag.err{{font-size:9px;background:var(--redb);color:var(--red);padding:1px 5px;border-radius:10px;font-weight:700}}
.brow{{display:flex;align-items:center;gap:8px;margin:3px 0}}.blab{{width:140px;font-size:12px;text-align:right}}
.btrack{{flex:1;background:#eee;border-radius:3px;height:12px}}.bfill{{height:12px;border-radius:3px}}.bval{{width:28px;font-weight:700;font-size:12px}}
.foot{{margin-top:16px;padding-top:8px;border-top:1px solid var(--line);font-size:10px;color:var(--mut)}}
</style></head><body>
<div class=head>
  <div><div class=name>Instituto Dayane Mafra</div><div class=sub>Fila de Prioridade Comercial · ao vivo</div></div>
  <div class=meta>Atualizado: {esc((quando or '')[:16].replace('T',' '))}<br>recarrega sozinho a cada ~{POLL_MINUTES} min</div>
</div>
<div class=kpis>
  <div class=kpi><div class=v>{res.get('total_leads_pipeline',0)}</div><div class=l>Leads no pipeline</div></div>
  <div class='kpi alert'><div class=v>{r.get('ativos_sem_agenda',0)}</div><div class=l>Ativos sem avaliação</div></div>
  <div class='kpi alert'><div class=v>{r.get('erros_cadastro',0)}</div><div class=l>Erros de cadastro</div></div>
  <div class=kpi><div class=v>{r.get('em_resgate',0)}</div><div class=l>Em resgate</div></div>
</div>
<h2>Agir agora — ordenado por prioridade</h2>
<table><thead><tr><th>#</th><th>Lead</th><th>Etapa</th><th>Vendedor</th><th>O que fazer</th></tr></thead><tbody>{rows}</tbody></table>
<h2>Saúde do funil — leads por etapa</h2>{bars}
<div class=foot>Fonte: API oficial do Clinic Expert (CRM · Agenda · Vendas) · só leitura. Origem real (pago×orgânico) e tempo exato sem resposta vêm da conversa (camada à parte).</div>
</body></html>"""




# ---- crachá (token do CliniChat): recebe do navegador e guarda no Firestore ----
import firebase_writer as _fw
_INGEST_SECRET = os.environ.get("INGEST_SECRET", "") or WEBHOOK_SECRET

@app.post("/ingest_token")
async def ingest_token(request: Request, x_idm_secret: str = Header(default="")):
    if not _INGEST_SECRET or not hmac.compare_digest(x_idm_secret, _INGEST_SECRET):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        body = await request.json()
    except Exception:
        body = {}
    token = (body.get("token") or "").strip()
    if not token.startswith("eyJ") or len(token) < 100:
        raise HTTPException(status_code=400, detail="token invalido")
    ok = _fw.save_token(token, origem=body.get("origem"))
    return {"ok": ok, **_fw.token_info()}


def _jwt_payload(tok):
    import base64 as _b64, json as _js
    try:
        seg = tok.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        return _js.loads(_b64.urlsafe_b64decode(seg.encode()).decode("utf-8", "ignore"))
    except Exception:
        return {}


def _validar_e_salvar_cracha(token, origem):
    # So guarda se: (1) e JWT do clinichat da clinica 57166, (2) a CliniChat aceita de verdade,
    # (3) nao e mais velho que o cracha guardado (nunca rebaixa a validade).
    token = (token or "").strip()
    if not token.startswith("eyJ") or len(token) < 100:
        return {"ok": False, "motivo": "token invalido"}
    pl = _jwt_payload(token)
    if pl.get("aud") != "clinichat" or str(pl.get("clinic_id")) != "57166":
        return {"ok": False, "motivo": "nao e cracha do CliniChat do Instituto"}
    try:
        atual = _fw.get_token()
        exp_atual = _jwt_payload(atual).get("exp", 0) if atual else 0
    except Exception:
        exp_atual = 0
    if exp_atual and (pl.get("exp") or 0) <= exp_atual:
        return {"ok": True, "ja_estava_em_dia": True, "cracha": _fw.token_info()}
    import urllib.request as _u, urllib.error as _ue
    url = ("https://clinichat.clinicaexperts.com.br/contact-channel"
           "?from=0&to=1&orderBy=lastMessageTime%3ADESC&filters=%7B%7D")
    req = _u.Request(url, headers={"Authorization": "Bearer " + token,
                                   "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/129.0.0.0",
                                   "Accept": "application/json"})
    try:
        with _u.urlopen(req, timeout=20) as r:
            if r.status != 200:
                return {"ok": False, "motivo": "CliniChat recusou", "status": r.status}
    except _ue.HTTPError as e:
        return {"ok": False, "motivo": "CliniChat recusou", "status": e.code}
    except Exception as e:
        return {"ok": False, "motivo": str(e)[:100]}
    saved = _fw.save_token(token, origem=origem or "favorito")
    return {"ok": bool(saved), "validado_na_clinichat": True, "cracha": _fw.token_info()}


@app.post("/ingest_cracha")
async def ingest_cracha(request: Request):
    # 31/10: renova o cracha do CliniChat SEM segredo (igual ao /ingest_app_jwt).
    try:
        body = await request.json()
    except Exception:
        body = {}
    return _validar_e_salvar_cracha(body.get("token"), body.get("origem"))


# ---- 28/11: RENOVACAO AUTOMATICA do cracha (sem favorito, sem celular) ----
# Achado de 28/11: GET api.clinicaexperts.com.br/api/professional com o app_jwt (Senha IDM) devolve
# professional.clinic_permissions.clini_chat.jwt = cracha NOVO de 7 dias, gerado na hora.
# Logo o backend renova sozinho enquanto o app_jwt valer. Passa pelas mesmas travas do favorito.
CRACHA_AUTO_HORAS = float(os.environ.get("CRACHA_AUTO_HORAS", "120"))   # renova quando faltar <= isso
CE_CLINIC_REF = os.environ.get("CE_CLINIC_REF", "6TQ4D")
_CRACHA_AUTO = {"ultima_tentativa": None, "ultimo_ok": None, "resultado": None, "erro": None,
                "renovacoes": 0, "falhas_seguidas": 0}
_cracha_auto_lock = threading.Lock()

def _buscar_cracha_no_ce():
    import urllib.request as _u, urllib.error as _ue, json as _js
    tok = _cruz._app_jwt()
    if not tok:
        return None, "sem app_jwt (Senha IDM) guardado"
    tok = tok.strip().strip('"')
    req = _u.Request("https://api.clinicaexperts.com.br/api/professional?clinic-reference=" + CE_CLINIC_REF,
                     headers={"Authorization": "Bearer " + tok, "clinic-reference": CE_CLINIC_REF,
                              "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/129.0.0.0",
                              "Accept": "application/json"})
    try:
        with _u.urlopen(req, timeout=25) as r:
            data = _js.loads(r.read().decode("utf-8", "ignore") or "{}")
    except _ue.HTTPError as e:
        return None, "CE recusou a Senha IDM (HTTP %s)" % e.code
    except Exception as e:
        return None, "erro de rede: " + str(e)[:80]
    try:
        jwt = data["professional"]["clinic_permissions"]["clini_chat"]["jwt"]
    except Exception:
        jwt = None
    if not jwt:   # plano B: procura em qualquer lugar da resposta
        def _acha(o, d=0):
            if d > 7 or not isinstance(o, (dict, list)):
                return None
            it = o.values() if isinstance(o, dict) else o
            for v in it:
                if isinstance(v, str) and v.startswith("eyJ") and _jwt_payload(v).get("aud") == "clinichat":
                    return v
                r2 = _acha(v, d + 1)
                if r2:
                    return r2
            return None
        jwt = _acha(data)
    if not jwt:
        return None, "resposta do CE sem cracha (formato mudou?)"
    return jwt, None

def _aviso_cracha_auto(agora, motivo, ti, teste=False):
    # 28/11 (pedido do Xandao): falhou a renovacao automatica -> WhatsApp dele na hora (1x por dia);
    # e quando voltar a renovar, avisa tambem. O canal (CliniChat) ainda funciona: o cracha atual segue valido.
    try:
        db = _fw._get_db()
        hh = ti.get("expira_em_horas")
        if teste:
            k = "cracha_auto_teste_" + agora.date().isoformat()
            txt = ("🧪 TESTE (pode ignorar). Assim chega o aviso real:\n\n⚠️ Jarbas: a renovação automática do crachá da CliniChat FALHOU (exemplo). "
                   "O crachá atual ainda vale %s h. Provável causa: Senha IDM vencida. "
                   "Renove a Senha IDM pelo favorito no notebook com o Clinic Expert aberto."
                   % (("%d" % int(hh)) if hh is not None else "?"))
        elif motivo:
            k = "cracha_auto_falha_" + agora.date().isoformat()
            txt = ("⚠️ Jarbas: a renovação automática do crachá da CliniChat FALHOU (%s). "
                   "O crachá atual ainda vale %s h. Provável causa: Senha IDM vencida. "
                   "Renove a Senha IDM pelo favorito no notebook com o Clinic Expert aberto."
                   % (motivo, ("%d" % int(hh)) if hh is not None else "?"))
        else:
            k = "cracha_auto_voltou_" + agora.date().isoformat()
            txt = "✅ Jarbas: a renovação automática do crachá da CliniChat voltou a funcionar. Crachá renovado para 7 dias."
        ref = db.collection("escuta_alertas").document(k) if db else None
        if ref is not None and ref.get().exists:
            return
        r = _diario.enviar(txt)
        if ref is not None:
            ref.set({"enviado_em": agora.isoformat(timespec="seconds"), "ok": r.get("ok"), "erro": r.get("erro"), "motivo": motivo})
    except Exception as e:
        print("[cracha_auto] aviso erro:", repr(e)[:120], flush=True)

def _renovar_cracha_auto(motivo="poll", forcar=False):
    if not _cracha_auto_lock.acquire(blocking=False):
        return {"ok": False, "skip": "ja rodando"}
    try:
        agora = _sp_now()
        if motivo == "poll" and agora.hour < 6:          # regra 30/10: nada das 00h as 06h
            return {"ok": True, "skip": "pausa 00h-06h"}
        ti = _fw.token_info()
        hh = ti.get("expira_em_horas")
        if not forcar and hh is not None and not ti.get("vencido") and hh > CRACHA_AUTO_HORAS:
            return {"ok": True, "skip": "em dia (%.0fh)" % hh}
        _CRACHA_AUTO["ultima_tentativa"] = agora.isoformat(timespec="seconds")
        jwt, err = _buscar_cracha_no_ce()
        res = _validar_e_salvar_cracha(jwt, "auto") if jwt else {"ok": False, "motivo": err}
        _CRACHA_AUTO["resultado"] = {k: v for k, v in res.items() if k != "cracha"}
        if res.get("ok"):
            if _CRACHA_AUTO["falhas_seguidas"] >= 2:
                _aviso_cracha_auto(agora, None, ti)       # avisa que voltou a renovar
            _CRACHA_AUTO["ultimo_ok"] = agora.isoformat(timespec="seconds")
            _CRACHA_AUTO["erro"] = None
            _CRACHA_AUTO["falhas_seguidas"] = 0
            if not res.get("ja_estava_em_dia"):
                _CRACHA_AUTO["renovacoes"] += 1
            try:
                _fw._get_db().collection("escuta_alertas").document("cracha_auto").set(
                    {"ultimo_ok": _CRACHA_AUTO["ultimo_ok"], "erro": None, "origem": motivo}, merge=True)
            except Exception:
                pass
        else:
            _CRACHA_AUTO["erro"] = res.get("motivo")
            _CRACHA_AUTO["falhas_seguidas"] += 1
            if _CRACHA_AUTO["falhas_seguidas"] >= 2:      # 2 falhas seguidas (2 h) = avisa no WhatsApp
                _aviso_cracha_auto(agora, res.get("motivo"), ti)
            try:
                _fw._get_db().collection("escuta_alertas").document("cracha_auto").set(
                    {"ultima_falha": agora.isoformat(timespec="seconds"), "erro": res.get("motivo")}, merge=True)
            except Exception:
                pass
        print("[cracha_auto] %s -> %s" % (motivo, _CRACHA_AUTO["resultado"]), flush=True)
        return {"ok": bool(res.get("ok")), **_CRACHA_AUTO, "cracha": _fw.token_info()}
    except Exception as e:
        _CRACHA_AUTO["erro"] = repr(e)[:120]
        return {"ok": False, "erro": _CRACHA_AUTO["erro"]}
    finally:
        _cracha_auto_lock.release()

_CRACHA_AUTO_MANUAL = {"t": 0.0}

@app.get("/cracha_auto")
def cracha_auto_status(renovar: bool = False, teste_aviso: bool = False):
    # publico, sem PII. renovar=1 forca uma renovacao (no maximo 1 a cada 10 min).
    # teste_aviso=1 manda 1 aviso de TESTE no WhatsApp do Xandao (no maximo 1 por dia; pedido dele em 28/11).
    import time as _t
    if teste_aviso:
        _aviso_cracha_auto(_sp_now(), None, _fw.token_info(), teste=True)
    if renovar and _t.time() - _CRACHA_AUTO_MANUAL["t"] > 600:
        _CRACHA_AUTO_MANUAL["t"] = _t.time()
        r = _renovar_cracha_auto("manual", forcar=True)
        r.pop("cracha", None)
    return {"auto": dict(_CRACHA_AUTO), "limite_horas": CRACHA_AUTO_HORAS, "cracha": _fw.token_info()}

def _cracha_auto_agendar(tentativa=0):
    # roda 40s depois do startup: o scheduler do coletor so existe depois que todos os startups rodaram
    try:
        _coletor.registrar_extra("cracha_auto", lambda: dict(_CRACHA_AUTO))
        if _coletor._SCHED is None:
            if tentativa < 10:
                threading.Timer(30, lambda: _cracha_auto_agendar(tentativa + 1)).start()
            else:
                print("[cracha_auto] sem scheduler do coletor; usando o proprio", flush=True)
                _s = BackgroundScheduler(timezone="America/Sao_Paulo")
                _s.add_job(lambda: _renovar_cracha_auto("poll"), "cron", hour="6-23", minute=17)
                _s.start()
            return
        _coletor._SCHED.add_job(lambda: _renovar_cracha_auto("poll"), "cron", hour="6-23", minute=17)
        print("[cracha_auto] ligado: de hora em hora 06h-23h, renova com <= %.0fh" % CRACHA_AUTO_HORAS, flush=True)
        _renovar_cracha_auto("startup")
    except Exception as e:
        print("[cracha_auto] nao iniciou:", repr(e)[:120], flush=True)

# ---------------- Monitor do Meta (28/11): campanha/anuncio novo ou que entrou no ar, 24 h ----------------
import meta_monitor as _mmon

def _meta_monitor_agendar(tentativa=0):
    try:
        if _coletor._SCHED is None:
            if tentativa < 10:
                threading.Timer(30, lambda: _meta_monitor_agendar(tentativa + 1)).start()
            else:
                _s = BackgroundScheduler(timezone="America/Sao_Paulo")
                _s.add_job(lambda: _mmon.rodar("poll"), "cron", minute=7)
                _s.start()
            return
        _coletor._SCHED.add_job(lambda: _mmon.rodar("poll"), "cron", minute=7)   # 24 h (excecao aprovada 28/11)
        _coletor.registrar_extra("meta_monitor", _mmon.status)
        print("[meta_monitor] ligado: de hora em hora, 24 h", flush=True)
        _mmon.rodar("startup")
    except Exception as e:
        print("[meta_monitor] nao iniciou:", repr(e)[:120], flush=True)

@app.on_event("startup")
def _meta_monitor_start():
    threading.Timer(70, _meta_monitor_agendar).start()

@app.get("/meta_monitor")
def meta_monitor(k: str = "", rodar: int = 0):
    """Status do monitor do Meta; rodar=1 forca uma rodada. Protegido por chave."""
    if not TINTIM_WEBHOOK_KEY or k != TINTIM_WEBHOOK_KEY:
        raise HTTPException(status_code=401, detail="nao autorizado")
    return _mmon.rodar("manual") if rodar else _mmon.status()

@app.get("/meta_monitor/teste_gatilho")
def meta_monitor_teste_gatilho(k: str = ""):
    """Prova: cria gatilho de teste no CE, confere, remove e confere. Protegido por chave."""
    if not TINTIM_WEBHOOK_KEY or k != TINTIM_WEBHOOK_KEY:
        raise HTTPException(status_code=401, detail="nao autorizado")
    return _mmon.teste_gatilho()

@app.on_event("startup")
def _cracha_auto_start():
    threading.Timer(40, _cracha_auto_agendar).start()

@app.get("/token_status")
def token_status(_: bool = Depends(_auth)):
    return _fw.token_info()


@app.get("/cracha_status")
def cracha_status_publico():
    return _fw.token_info()


@app.post("/ingest_app_jwt")
async def ingest_app_jwt(request: Request):
    # Recebe o app_jwt (Sanctum) da sessao logada do CE e SO guarda se ele realmente funciona
    # na API interna de CRM (auto-validacao: nao precisa de segredo, so um token valido passa).
    try:
        body = await request.json()
    except Exception:
        body = {}
    token = (body.get("token") or "").strip()
    if len(token) < 20:
        raise HTTPException(status_code=400, detail="token invalido")
    import urllib.request as _u, urllib.error as _ue
    req = _u.Request("https://api.clinicaexperts.com.br/api/crm/opportunity?page=1&per_page=1",
                     headers={"Authorization": "Bearer " + token,
                              "User-Agent": "Mozilla/5.0 Chrome/129.0", "Accept": "application/json"})
    try:
        with _u.urlopen(req, timeout=20) as r:
            ok_ce = (r.status == 200)
    except _ue.HTTPError as e:
        return {"ok": False, "motivo": "token nao validou no CE", "status": e.code}
    except Exception as e:
        return {"ok": False, "motivo": str(e)[:100]}
    if not ok_ce:
        return {"ok": False, "motivo": "token nao validou no CE"}
    saved = _fw.save_app_jwt(token, origem=body.get("origem"))
    return {"ok": bool(saved), "validado_no_ce": True}


@app.get("/gate")
def gate_check():
    import motor_cruzamento as _o
    try:
        _of, _cf, _on, nopps, diag = _o._indice_ce()
        g = _o.verificar_gate()
        return {"gate": g, "diag": diag, "tem_app_jwt": _o._app_jwt() is not None, "app_jwt": _fw.app_jwt_info()}
    except Exception as e:
        return {"erro": str(e)[:200]}


# ---- CORS p/ receber o crachá direto da página do CE ----
from fastapi.middleware.cors import CORSMiddleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.environ.get("ALLOW_ORIGINS","https://app.clinicaexperts.com.br,https://instituto-mafra-sistema.netlify.app").split(",") if o.strip()],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/diag_clinichat")
def diag_clinichat():
    import urllib.request, urllib.error, json as _json
    tok = _fw.get_token()
    if not tok:
        return {"ok": False, "motivo": "sem cracha"}
    url = ("https://clinichat.clinicaexperts.com.br/contact-channel"
           "?from=0&to=1&orderBy=lastMessageTime%3ADESC&filters=%7B%22status%22%3A%22inbox%22%7D")
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + tok,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            status = r.status
            data = _json.loads(r.read().decode("utf-8", "ignore") or "{}")
        total = None
        if isinstance(data, dict):
            pg = data.get("pagination") or {}
            total = pg.get("total")
        return {"ok": True, "status": status, "inbox_total": total}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "motivo": "http"}
    except Exception as e:
        return {"ok": False, "motivo": str(e)[:120]}


# ---- Bloco B: motor de cruzamento (conversa = verdade; so-leitura) ----
import motor_cruzamento as _cruz
_last_cruz = {"result": None, "quando": None}
_cruz_lock = threading.Lock()

def _sp_now():
    return dt.datetime.utcnow() - dt.timedelta(hours=3)

def _rodar_cruzamento(motivo="poll"):
    if motivo == "poll" and _sp_now().hour < 6:       # 30/10: roda 06h00-23h59
        return {"ok": True, "skip": "pausa 00h-06h"}
    if not _cruz_lock.acquire(blocking=False):
        return {"ok": True, "skip": "ja rodando"}
    try:
        res = _cruz.rodar_cruzamento()
        _last_cruz["result"] = res
        _last_cruz["quando"] = res.get("gerado_em")
        return res
    except Exception as e:
        import traceback as _tb
        _last_cruz["erro"] = repr(e)[:300]; _last_cruz["erro_em"] = _sp_now().isoformat(timespec="seconds")
        print("[cruzamento] erro:", e); print(_tb.format_exc(), flush=True)
        return {"ok": False, "erro": str(e)[:160]}
    finally:
        _cruz_lock.release()

@app.post("/run_orfaos")
def rodar_cruzamento_now(x_idm_secret: str = Header(default="")):
    if not WEBHOOK_SECRET or not hmac.compare_digest(x_idm_secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=401, detail="unauthorized")
    threading.Thread(target=_rodar_cruzamento, args=("manual",), daemon=True).start()
    return {"ok": True, "started": True}

@app.get("/orfaos.json")
def cruzamento_json():
    return {"ok": True, "quando": _last_cruz["quando"], "result": _last_cruz["result"], "erro": _last_cruz.get("erro"), "progresso": _cruz.PROG}


# ---- Jarbas: analise por lead (sob demanda; modelo via JARBAS_MODEL) ----
import jarbas as _jarbas

def _jarbas_auth(authorization: str, x_idm_secret: str) -> bool:
    # admin/teste: header secreto == WEBHOOK_SECRET
    if WEBHOOK_SECRET and x_idm_secret and hmac.compare_digest(x_idm_secret, WEBHOOK_SECRET):
        return True
    # navegador: Firebase ID token (Bearer) de usuario autenticado do projeto
    if authorization.startswith("Bearer "):
        tok = authorization[7:].strip()
        try:
            from firebase_admin import auth as _fbauth
            _fw._get_db()  # garante o app firebase inicializado
            _fbauth.verify_id_token(tok)
            return True
        except Exception:
            return False
    return False

@app.get("/jarbas/analise")
def jarbas_analise(conv_id: str, nome: str = "", temperatura: str = "", origem: str = "",
                   authorization: str = Header(default=""), x_idm_secret: str = Header(default="")):
    if not _jarbas_auth(authorization, x_idm_secret):
        raise HTTPException(status_code=401, detail="unauthorized")
    return _jarbas.analisar(conv_id, {"nome": nome, "temperatura": temperatura, "origem": origem})


@app.get("/jarbas/teste")
def jarbas_teste(x_idm_secret: str = Header(default="")):
    # Smoke-test protegido: pega a 1a conversa real do inbox e roda o Jarbas.
    if not WEBHOOK_SECRET or not hmac.compare_digest(x_idm_secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=401, detail="unauthorized")
    convs = _cruz._lista("inbox", cap=80)
    tentativas = 0
    for c in convs:
        cid = c.get("conversationId")
        if not cid:
            continue
        tentativas += 1
        if tentativas > 15:
            break
        res = _jarbas.analisar(cid, {"nome": (c.get("contact") or {}).get("name") or "", "temperatura": "", "origem": ""})
        if res.get("ok"):
            return {"usou_conv": cid, "tentativas": tentativas, "analise": res}
    return {"ok": False, "motivo": "nenhuma conversa analisavel no inbox", "tentativas": tentativas}


# ---- Termometro: Haiku classifica os leads do inbox em quente/morno/frio ----
_TERM = {"result": None, "quando": None}
_term_lock = threading.Lock()
_TERM_CACHE = {}
_TEMP_OVERRIDE = {}  # conv_id -> temperatura da leitura profunda (drawer); vence o batch
_TERM_MEM = {"sujo": False, "carregado": False}

def _salvar_memoria_termometro(db):
    # 30/10: memoria do termometro no banco -> reinicio/deploy NAO zera mais; so reclassifica mudanca/novo.
    try:
        itens = {str(cid): {"lt": v[0][0], "ident": v[0][1], "ver": (v[0][2] if len(v[0]) > 2 else ""), "cls": v[1]}
                 for cid, v in _TERM_CACHE.items()}
        db.collection(os.environ.get("TERM_COLL", "escuta_termometro")).document("memoria").set(
            {"itens": itens, "override": {str(k): v for k, v in _TEMP_OVERRIDE.items()},
             "salvo_em": _sp_now().isoformat(timespec="seconds")})
        _TERM_MEM["sujo"] = False
    except Exception as e:
        print("[termometro] memoria save erro:", e, flush=True)

def _carregar_memoria_termometro(db):
    try:
        d = db.collection(os.environ.get("TERM_COLL", "escuta_termometro")).document("memoria").get()
        if not d.exists:
            return 0
        v = d.to_dict() or {}
        n = 0
        for cid, it in (v.get("itens") or {}).items():
            if cid not in _TERM_CACHE and isinstance(it, dict) and it.get("cls"):
                _TERM_CACHE[cid] = ((it.get("lt") or "", it.get("ident") or "novo", it.get("ver") or ""), it["cls"])
                n += 1
        for cid, t in (v.get("override") or {}).items():
            _TEMP_OVERRIDE.setdefault(cid, t)
        _TERM_MEM["carregado"] = True
        print("[termometro] memoria carregada do banco: %d leads" % n, flush=True)
        return n
    except Exception as e:
        print("[termometro] memoria load erro:", e, flush=True)
        return 0
_TEMP_MODEL = os.environ.get("JARBAS_TEMP_MODEL", "claude-haiku-5-5")

def _fonte_de_leads():
    # Abstrai a FONTE de leads. Hoje: inbox do CliniChat (WhatsApp unico) + gate de identidade.
    # Futuro (numero dedicado so de leads): TERM_FONTE=dedicado -> inbox ja 100% lead, sem gate.
    # Trocar e 1 env var; o modulo do gate fica removivel sem tocar termometro/painel/Jarbas.
    modo = os.environ.get("TERM_FONTE", "inbox_ce")
    convs = _cruz._lista("inbox", cap=int(os.environ.get("TERM_CAP", "80")))
    aplicar_gate = (modo != "dedicado")
    return convs, aplicar_gate

TERM_CRITERIO = "v4c"     # 01/12: v4 = v3 + desfecho (recusou/adiou -> Encerrar) (mudar a versao reclassifica todos)
TERM_DIAS_QUENTE = int(os.environ.get("TERM_DIAS_QUENTE", "3"))
TERM_DIAS_MORNO = int(os.environ.get("TERM_DIAS_MORNO", "10"))
TERM_SLA_RESP_MIN = int(os.environ.get("TERM_SLA_RESP_MIN", "15"))   # 01/12: lead sem resposta ha 15 min uteis tambem aparece em Quente

def _min_uteis_desde(iso):
    """Minutos em horario comercial (seg-sab, 9h-19h SP, mesma regra do SLA do Diario) entre iso e agora."""
    try:
        d = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        ini = d.astimezone(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(hours=3)
        fim = dt.datetime.utcnow() - dt.timedelta(hours=3)
        tot = 0.0
        dia = ini.date()
        while dia <= fim.date():
            if dia.weekday() < 6:
                a = max(ini, dt.datetime.combine(dia, dt.time(9, 0)))
                b = min(fim, dt.datetime.combine(dia, dt.time(19, 0)))
                if b > a:
                    tot += (b - a).total_seconds() / 60.0
            dia += dt.timedelta(days=1)
        return int(tot)
    except Exception:
        return None
_FICHAS_T = {"t": 0.0, "d": {}}

def _fichas_termometro(ttl=300):
    """fone -> {tipo, interno, esperando, ultima_msg_de, ultima_msg_em} da ficha viva (cache 5 min)."""
    import time as _tm
    if _FICHAS_T["d"] and _tm.time() - _FICHAS_T["t"] < ttl:
        return _FICHAS_T["d"]
    try:
        db = _fw._get_db()
        out = {}
        if db:
            for d in db.collection("escuta_leads").stream():
                x = d.to_dict() or {}
                out[d.id] = {"tipo": x.get("tipo_contato"), "interno": x.get("interno"), "esperando": x.get("esperando"),
                             "ultima_msg_de": x.get("ultima_msg_de"), "ultima_msg_em": x.get("ultima_msg_em"),
                             "primeira_chegada": x.get("primeira_chegada"),
                             "msgs_equipe": x.get("msgs_equipe_humanas"), "msgs_lead": x.get("msgs_lead"),
                             "servicos": (x.get("ia") or {}).get("servicos") or [],
                             "dono": ((x.get("crm") or {}).get("vendedor") or (x.get("conduta") or {}).get("atendente"))}
            for d in db.collection("escuta_tipo_manual").stream():      # 30/10: botao "Nao e lead" vence a IA
                m = d.to_dict() or {}
                if m.get("tipo"):
                    out.setdefault(d.id, {})["tipo"] = m["tipo"]
        _FICHAS_T.update({"t": _tm.time(), "d": out})
    except Exception as e:
        print("[termometro] fichas erro:", repr(e)[:100], flush=True)
        _FICHAS_T["t"] = _tm.time() - ttl + 60
    return _FICHAS_T["d"]

def _dias_desde(iso):
    try:
        d = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return round((dt.datetime.now(dt.timezone.utc) - d).total_seconds() / 86400.0, 1)
    except Exception:
        return None

def _dm(iso, hora=False):
    s = str(iso or "")
    if len(s) < 10:
        return "?"
    r = s[8:10] + "/" + s[5:7]
    if hora and len(s) >= 16 and s[11:16] != "00:00":
        r += " " + s[11:16]
    return r

def _rodar_termometro(motivo="poll"):
    import time as _t
    if motivo == "poll" and _sp_now().hour < 6:       # 30/10: roda 06h00-23h59
        return {"ok": True, "skip": "pausa 00h-06h"}
    if not _term_lock.acquire(blocking=False):
        return {"ok": True, "skip": "ja rodando"}
    try:
        print("[termometro] iniciando passada (%s)" % motivo, flush=True)
        universo = ((_last_cruz.get("result") or {}).get("universo")) or []
        if not universo:
            print("[termometro] universo do cruzamento ainda nao pronto; pulando", flush=True)
            return {"ok": True, "skip": "universo nao pronto"}
        orc = int(os.environ.get("TERM_BATCH", "20"))
        baldes = {"responder_agora": [], "quente": [], "morno": [], "frio": [], "cross_sell": [],
                  "operacional": [], "revisar": [], "pendente": [], "agendado": []}
        escalados = []
        fichas = _fichas_termometro()
        fora = {}
        atencao = []
        feitas = 0
        tratados = {}
        try:
            import firebase_writer as _fw2
            _dbt = _fw2._get_db()
            if _dbt:
                for _d in _dbt.collection("escuta_tratados").stream():
                    tratados[_d.id] = _d.to_dict()
        except Exception as _e:
            print("[termometro] tratados erro:", _e, flush=True)
        alertas = []
        for L in universo:
            cid = L.get("conv")
            if not cid:
                continue
            cid = str(cid)   # 30/10: id SEMPRE texto (memoria no banco e override do drawer usam texto; int nao casava)
            ident = L.get("identidade") or "novo"
            sit = L.get("situacao") or "sem_opp"
            if ident != "cliente" and sit == "perdido":
                continue  # Perdido/Desqualificado -> Reativacao (depois)
            vazamento = bool(ident != "cliente" and sit == "sem_opp")
            nome = L.get("nome"); fone_raw = L.get("telefone"); lt = L.get("lt") or ""
            chave = (lt, ident, TERM_CRITERIO)
            cache = _TERM_CACHE.get(cid)
            if cache and cache[0] == chave:
                cls = cache[1]
            elif feitas < orc:
                cls = _jarbas.classifica_lead(cid, _TEMP_MODEL, ident)
                feitas += 1; _t.sleep(0.4)
                if cls.get("temperatura") in ("quente", "morno", "frio", "cross_sell", "operacional", "nao_lead"):
                    _TERM_CACHE[cid] = (chave, cls)
            elif cache:
                cls = cache[1]
            else:
                cls = {"temperatura": "pendente", "motivo": "aguardando classificacao"}
            t = cls.get("temperatura")
            if t == "nao_lead":
                _fx0 = fichas.get(_cruz._fone(L.get("telefone"))) or {}
                if ident == "cliente":
                    t = "operacional"
                elif _fx0.get("msgs_lead") == 0:
                    t = "frio"      # 01/12 regra fixa: quem nunca respondeu e lead frio, nao "nao e lead"
                else:   # 01/12: fornecedor/vaga/teste/spam lido pela IA sai do funil
                    fora["nao_lead_ia"] = fora.get("nao_lead_ia", 0) + 1
                    continue
            if t not in baldes or t == "pendente" or t == "responder_agora":
                t = "revisar" if t != "pendente" else "pendente"
            # ---- 30/10 regras novas (gestor) ----
            # (a) abrir o lead no painel NAO muda mais a temperatura (o override do drawer foi aposentado)
            fk = _cruz._fone(fone_raw)
            fx = fichas.get(fk) or {}
            tipo = fx.get("tipo")
            if fx.get("interno") or tipo in ("fornecedor_parceiro", "teste_interno", "equipe_interna", "spam"):
                fora[tipo or "interno"] = fora.get(tipo or "interno", 0) + 1
                continue
            # (b) paciente nunca fica em Quente/Morno/Frio
            if ident == "cliente" and t in ("quente", "morno"):
                t = "cross_sell"
            elif ident == "cliente" and t == "frio":
                t = "operacional"
            # (c) temperatura com prazo: Quente so ate 3 dias da ultima conversa; Morno ate 10; depois Frio
            dias = _dias_desde(lt)
            if ident != "cliente" and t in ("quente", "morno", "frio") and dias is not None:
                if dias > TERM_DIAS_MORNO:
                    t = "frio"
                elif dias > TERM_DIAS_QUENTE and t == "quente":
                    t = "morno"
            # 01/12 regra deterministica: primeiro contato (equipe ainda nao escreveu) nunca e frio
            if ident != "cliente" and t == "frio" and not (fx.get("msgs_equipe") or 0) and (dias is None or dias <= TERM_DIAS_MORNO):
                t = "morno"
            # (d) proximo passo no CRM (tarefa com data ou agendamento futuro)
            pp = {}
            try:
                pp = _cruz.proximo_passo(fone_raw) if fk else {}
            except Exception:
                pp = {}
            if ident != "cliente" and pp.get("tipo") == "agendamento":
                t = "agendado"          # ja converteu o passo: sai do funil de temperatura
            de = L.get("de") or fx.get("ultima_msg_de")
            esperando = (de == "lead") and not (fx.get("esperando") == "encerrada" and (fx.get("ultima_msg_em") or "")[:16] >= (lt or "")[:16])
            if esperando:
                # 30/10: confirmacao/agradecimento do lead ou reacao (emoji) da equipe = respondido
                try:
                    _u = _cruz.ultima_do_lead(cid, lt)
                except Exception:
                    _u = None
                if _u and (_u.get("confirmacao") or _u.get("reagida") or _u.get("de") == "equipe"):
                    esperando = False
            # 01/12 (Xandao): recusou/adiou -> Encerrar (agradecer + Perdido; adiou: + tarefa com data). Nunca sobe para Quente.
            _desf = cls.get("desfecho") if ident != "cliente" and t != "agendado" else None
            acao = {"recusou": "encerrar", "adiou": "encerrar_retorno"}.get(_desf or "")
            # 01/12 regra fixa: pos-op que "adiou" costuma ser cirurgia marcada para depois (stand-by ainda em decisao) -> sem acao
            if acao == "encerrar_retorno" and any(str(s).startswith("pos_op") for s in (fx.get("servicos") or [])):
                acao = None
            if acao and t in ("quente", "morno"):
                t = "frio"
            if ident == "cliente" or t == "agendado":
                em_dia = not esperando
            else:
                em_dia = bool(pp.get("ok")) and not esperando
            if acao:
                em_dia = False
                if esperando:
                    pend = ("Encerrar: agradecer e marcar Perdido" if acao == "encerrar"
                            else "Encerrar com retorno: avisar quando retomamos, marcar Perdido e criar tarefa com data")
                else:
                    pend = ("Marcar Perdido no CRM" if acao == "encerrar"
                            else ("Marcar Perdido no CRM" if pp.get("tipo") == "tarefa" else "Marcar Perdido e criar tarefa com a data de retorno"))
            elif esperando:
                pend = "Lead esperando resposta"
            elif ident != "cliente" and sit == "sem_opp":
                pend = "Sem oportunidade no CRM"
            elif ident != "cliente" and pp.get("tipo") == "agendamento_sem_agenda":
                pend = "Etapa Agendamento sem horário na agenda"
            elif ident != "cliente" and pp.get("tipo") == "vencida":
                pend = "Tarefa vencida em " + _dm(pp.get("quando"))
            elif ident != "cliente" and not pp.get("ok"):
                pend = "Sem próximo passo no CRM (tarefa com data ou agendamento)"
            else:
                pend = ""
            if pp.get("tipo") == "agendamento":
                ok_txt = "Agendada " + _dm(pp.get("quando"), hora=True) + (" · atualize a etapa no CRM" if pp.get("atualizar_etapa") else "")
            elif pp.get("tipo") == "tarefa":
                ok_txt = "Próximo passo: tarefa " + _dm(pp.get("quando"))
            else:
                ok_txt = "Em dia"
            # (e) "Ja fiz" (tratado): vale ate o lead escrever de novo; confere no CRM; alerta so apos 24h sem nada
            tr = tratados.get(str(cid))
            alerta = ""
            if tr:
                lt_m = tr.get("lt_marcado") or ""
                if lt and lt_m and lt > lt_m:
                    tr = None            # lead escreveu depois da marcacao: marcacao vencida
            if tr and not em_dia:
                mins = (_t.time() - float(tr.get("ts") or 0)) / 60.0
                if mins < 15:
                    em_dia = True
                    ok_txt = "Conferindo no CRM (marcado há %d min)" % int(mins)
                elif mins >= 1440:
                    alerta = "marcado sem acao"
                    alertas.append({"conv": cid, "nome": nome, "marcado_em": tr.get("marcado_em")})
            # 30/10: quadro "Atencao agora" (dado errado ou risco de perder o lead)
            _prob = None
            if ident != "cliente" and pp.get("tipo") == "agendamento_sem_agenda":
                _prob = "Etapa Agendamento sem horário na agenda"
            elif ident != "cliente" and pp.get("tipo") == "agendamento" and pp.get("atualizar_etapa"):
                _prob = "Agendado, mas a etapa do CRM está desatualizada (%s)" % (pp.get("etapa") or "?")
            elif ident != "cliente" and sit == "sem_opp":
                _h1 = _dias_desde(fx.get("primeira_chegada"))
                if _h1 is not None and 2 <= _h1 * 24 and _h1 <= 7:      # lead NOVO: chegou ha 2h a 7 dias
                    _prob = "Lead sem oportunidade no CRM há %s" % (("%d h" % int(_h1 * 24)) if _h1 < 2 else ("%d dias" % int(_h1)))
            if alerta:
                _prob = "Marcado como feito há mais de 24h e o CRM segue sem próximo passo"
            if _prob:
                atencao.append({"conv": cid, "nome": nome, "telefone": fone_raw, "grupo": t, "problema": _prob,
                                "dono": fx.get("dono") or "sem dono"})
            _card = {"conv": cid, "nome": nome, "telefone": fone_raw, "lt": lt, "dias": dias,
                              "identidade": ident, "motivo": cls.get("motivo", ""), "acao": acao,
                              "alerta": alerta, "vazamento": vazamento,
                              "em_dia": bool(em_dia), "pendencia": "" if em_dia else pend,
                              "status_ok": ok_txt if em_dia else "",
                              "pp": {k: pp.get(k) for k in ("tipo", "quando", "etapa", "atualizar_etapa", "servico")} if pp else {}}
            # 01/12: lead esperando resposta nossa vai para "Responder agora" (topo), com a temperatura como rotulo;
            # se ficar 15 min uteis sem resposta, aparece TAMBEM em Quente (escalado), sem contar como quente.
            if esperando and not acao and ident != "cliente" and t in ("quente", "morno", "frio"):
                _card["temperatura"] = t
                _esp = _min_uteis_desde(lt)
                _card["espera_min"] = _esp
                baldes["responder_agora"].append(_card)
                if _esp is not None and _esp >= TERM_SLA_RESP_MIN:
                    escalados.append(dict(_card, escalado=True))
            else:
                baldes[t].append(_card)
        import datetime as _dtm
        _hoje = _sp_now().date().isoformat()
        _sem = (_sp_now().date() - _dtm.timedelta(days=7)).isoformat()
        _eh = _es = 0
        for L in universo:
            dcri = (L.get("criado") or "")[:10]
            if dcri:
                if dcri == _hoje:
                    _eh += 1
                if dcri >= _sem:
                    _es += 1
        try:
            _origem = ((_last_cruz.get("result") or {}).get("origem")) or {}
        except Exception:
            _origem = {}
        try:   # 04/12: "Origem (mes)" pela regra unica (chegadas de lead do mes; cliente da base e fora da conta nao entram)
            import origem_regra as _rgt
            if _rgt.usar():
                _mes, _cnt = _sp_now().strftime("%Y-%m"), {}
                for _rr in _rgt.ler().values():
                    for _ch in (_rr.get("chegadas") or []):
                        if str(_ch.get("criado") or "")[:7] != _mes or _ch.get("grupo") in ("fora", "base"):
                            continue
                        _k = _ch.get("origem") or "sem origem"
                        _cnt[_k] = _cnt.get(_k, 0) + 1
                if _cnt:
                    _origem = _cnt
        except Exception as _erg:
            print("[termometro] origem pela regra:", repr(_erg)[:100], flush=True)
        entrada = {"hoje": _eh, "semana": _es, "origem": _origem}
        for _k in baldes:
            baldes[_k].sort(key=lambda x: (x.get("em_dia", False), not (x.get("pendencia") == "Lead esperando resposta" or str(x.get("pendencia") or "").startswith("Encerrar")),
                                           "" if not x.get("lt") else "~" + "".join(chr(255 - ord(ch)) for ch in x["lt"])))
        try:   # 26/11: fila sem dona entra no "Atencao agora"
            _fdoc = __import__("firebase_writer")._get_db().collection("escuta_fila").document("atual").get().to_dict() or {}
            _fl = _fdoc.get("itens") or []
            # 01/12: fila velha (donos sem ler o CRM) NAO vira lista de "sem dona": vira 1 aviso de dado congelado
            try:
                _fg = _dtm.datetime.fromisoformat(str(_fdoc.get("gerado_em"))[:19])
                _fidade = (_sp_now().replace(tzinfo=None) - _fg).total_seconds() / 60.0
            except Exception:
                _fidade = 9999
            if _fidade > 20:
                atencao.insert(0, {"conv": None, "nome": "⛔ Fila de donos CONGELADA", "telefone": "", "grupo": "fila",
                                   "problema": "Sem leitura do CRM desde %s. A lista de leads sem dona volta quando a Senha IDM for renovada." % str(_fdoc.get("gerado_em") or "?").replace("T", " ")[:16],
                                   "dono": "Sistema"})
                _fl = []
            for _x in _fl:
                _m = _x.get("min_na_fila") or 0
                if _m >= 15:
                    atencao.append({"conv": None, "nome": _x.get("nome"), "telefone": _x.get("telefone"), "grupo": "fila",
                                    "problema": "Na fila sem dona há %s (%s)" % (("%d min" % _m) if _m < 120 else ("%d h" % (_m // 60)) if _m < 2880 else ("%d dias" % (_m // 1440)), _x.get("pipeline")),
                                    "dono": "Sem dona (fila)"})
            # 02/12 (Xandao): nao lead com oportunidade viva -> dar Desqualificado com o motivo
            for _x in (_fdoc.get("desqualificar") or []) if _fidade <= 20 else []:
                atencao.insert(0, {"conv": None, "nome": "🚫 " + str(_x.get("nome") or "?"), "telefone": _x.get("telefone"), "grupo": "fila",
                                   "problema": "Oportunidade de quem não é lead (%s). Dar Desqualificado no CE. %s" % (_x.get("pipeline"), _x.get("motivo")),
                                   "dono": _x.get("dona") or "Sem dona (fila)"})
        except Exception as _efl:
            print("[fila] atencao:", repr(_efl)[:100], flush=True)
        try:   # 03/12: origem sem prova -> dona pergunta "como conheceu" (lista gravada pelo origem_auto)
            import firebase_writer as _fwo
            _odoc = _fwo._get_db().collection("escuta_origem").document("pendentes").get().to_dict() or {}
            _ovelho = __import__("time").time() - float(_odoc.get("gerado_ts") or 0) > 2400   # rotina parada: nao mostra lista velha
            for _x in ([] if _ovelho else (_odoc.get("itens") or [])[:15]):
                atencao.append({"conv": None, "nome": "\U0001F4CD " + str(_x.get("nome") or "?"), "telefone": _x.get("telefone"), "grupo": "fila",
                                "problema": "Sem origem e sem prova na conversa. Pergunte: Como você conheceu o Instituto? (o Jarbas grava a origem)",
                                "dono": _x.get("dona") or "Sem dona (fila)"})
        except Exception as _eor:
            print("[origem] atencao:", repr(_eor)[:100], flush=True)
        contagem = {k: len(v) for k, v in baldes.items()}
        pendentes = {k: sum(1 for x in v if not x.get("em_dia")) for k, v in baldes.items()}
        # escalados entram na LISTA de Quente (no topo) mas nao na contagem de quentes
        escalados.sort(key=lambda x: -(x.get("espera_min") or 0))
        baldes["quente"] = escalados + baldes["quente"]
        contagem["quente_escalados"] = len(escalados)
        funil = contagem["responder_agora"] + contagem["quente"] + contagem["morno"] + contagem["frio"] + contagem["cross_sell"]
        res = {"gerado_em": _sp_now().isoformat(timespec="seconds"), "total": len(universo),
               "classificadas_no_ciclo": feitas, "em_cache": len(_TERM_CACHE),
               "fonte": "cruzamento", "gate": True,
               "funil": funil, "contagem": contagem, "entrada": entrada,
               "vazamento_total": sum(1 for _b in ("responder_agora", "quente", "morno", "frio", "cross_sell")
                                      for _l in baldes[_b] if _l.get("vazamento") and not _l.get("escalado")),
               "alertas": alertas, "pendentes": pendentes, "fora_do_termometro": fora, "atencao": atencao,
               "cracha": {k: __import__("firebase_writer").token_info().get(k) for k in ("expira_em_horas", "vencido", "nivel")},
               "crm": dict(_cruz.CRM_VIVO),
               "fonte_lista": getattr(_cruz, "_FONTE_ULTIMA", None),
               "regras": {"quente_ate_dias": TERM_DIAS_QUENTE, "morno_ate_dias": TERM_DIAS_MORNO},
               "agenda": {"n": _cruz._AGENDA.get("n"), "erro": _cruz._AGENDA.get("erro")}, **baldes}
        _TERM["result"] = res; _TERM["quando"] = res["gerado_em"]
        try:
            import firebase_writer as _fw
            db = _fw._get_db()
            if db:
                db.collection(os.environ.get("TERM_COLL", "escuta_termometro")).document("atual").set(res)
                if feitas or _TERM_MEM.get("sujo"):
                    _salvar_memoria_termometro(db)
        except Exception as e:
            print("[termometro] firestore erro:", e, flush=True)
        print("[termometro] %s funil=%d ciclo=%d cache=%d univ=%d" % (contagem, funil, feitas, len(_TERM_CACHE), len(universo)), flush=True)
        return res
    except Exception as e:
        import traceback as _tbk
        _TERM["erro"] = repr(e)[:200]; _TERM["erro_tb"] = _tbk.format_exc()[-900:]; _TERM["erro_em"] = _sp_now().isoformat(timespec="seconds")
        print("[termometro] erro:", repr(e), flush=True); return {"ok": False, "erro": str(e)[:140]}
    finally:
        _term_lock.release()

_LAST_TICK = {"term": 0.0, "cruz": 0.0}

def _maybe_tick():
    # Ciclo dirigido por trafego (o painel chama a cada ~90s): nao depende do scheduler.
    import time as _tt, threading as _th
    now = _tt.time()
    try:
        if now - _LAST_TICK["term"] > 55:
            _LAST_TICK["term"] = now
            if (_last_cruz.get("result") or {}).get("universo"):
                _th.Thread(target=lambda: _rodar_termometro("tick"), daemon=True).start()
        cruz_vazio = not ((_last_cruz.get("result") or {}).get("universo"))
        if (now - _LAST_TICK["cruz"] > 1800) or (cruz_vazio and now - _LAST_TICK["cruz"] > 90):
            _LAST_TICK["cruz"] = now
            _th.Thread(target=lambda: _rodar_cruzamento("tick"), daemon=True).start()
    except Exception as _e:
        print("[tick] erro:", _e, flush=True)


@app.get("/termometro.json")
def termometro_publico():
    _maybe_tick()
    # publico: so CONTAGEM (sem PII). Lista completa so pelo token.
    r = _TERM["result"] or {}
    return {"ok": True, "quando": _TERM["quando"], "contagem": r.get("contagem"),
            "total": r.get("total"), "novas": r.get("novas_classificacoes")}

@app.get("/p/{token}/termometro.json")
def termometro_link(token: str):
    if not PANEL_TOKEN or not hmac.compare_digest(token, PANEL_TOKEN):
        raise HTTPException(status_code=404, detail="not found")
    _maybe_tick()
    return {"ok": True, "quando": _TERM["quando"], "result": _TERM["result"],
            "diag": {"erro": _TERM.get("erro"), "erro_em": _TERM.get("erro_em"), "tb": _TERM.get("erro_tb"),
                     "travado": _term_lock.locked(), "cache": len(_TERM_CACHE), "memoria": dict(_TERM_MEM),
                     "ultimo_tick": _LAST_TICK.get("term")}}


# ======================= PAINEL DE LEADS (termometro) =======================
@app.get("/p/{token}/analise")
def painel_analise(token: str, conv_id: str, nome: str = "", temperatura: str = "",
                   identidade: str = "", telefone: str = ""):
    if not PANEL_TOKEN or not hmac.compare_digest(token, PANEL_TOKEN):
        raise HTTPException(status_code=404, detail="not found")
    ce = {}
    try:
        ce = _cruz.contexto_ce(telefone, nome) if telefone else {}
    except Exception as e:
        ce = {"erro": str(e)[:80]}
    _acao = ""
    try:   # 01/12: cartao com acao Encerrar -> Jarbas sugere a mensagem de encerramento
        for _b in ("frio", "morno", "quente", "responder_agora"):
            for _c in ((_TERM.get("result") or {}).get(_b) or []):
                if str(_c.get("conv")) == str(conv_id) and _c.get("acao"):
                    _acao = _c["acao"]
    except Exception:
        _acao = ""
    r = _jarbas.analisar(conv_id, {"nome": nome, "temperatura": temperatura,
                                   "origem": identidade, "identidade": identidade, "ce": ce,
                                   "telefone": telefone, "_origem": "drawer", "acao": _acao})
    if isinstance(r, dict):
        r["ce"] = ce
        try:  # 30/10: nota da abordagem (ficha viva) no drawer
            _f = _cruz._fone(telefone) if telefone else ""
            _db = _fw._get_db()
            _fx = (_db.collection("escuta_leads").document(_f).get().to_dict() or {}) if (_db and _f) else {}
            r["ficha"] = {"nota": _fx.get("nota"), "criterios": _fx.get("nota_criterios"),
                          "atendente": (_fx.get("conduta") or {}).get("atendente"), "tipo": _fx.get("tipo_contato")}
        except Exception:
            r["ficha"] = {}
        _tp = r.get("temperatura")
        # 30/10: abrir o lead NAO muda mais a temperatura (o lead sumia da lista ao ser aberto).
    return r

@app.get("/p/{token}/leads", response_class=HTMLResponse)
def painel_leads(token: str):
    if not PANEL_TOKEN or not hmac.compare_digest(token, PANEL_TOKEN):
        raise HTTPException(status_code=404, detail="not found")
    import os as _os
    _p = _os.path.join(_os.path.dirname(__file__), "painel_leads.html")
    with open(_p, encoding="utf-8") as _f:
        return HTMLResponse(_f.read())


@app.post("/p/{token}/tratar")
def painel_tratar(token: str, conv_id: str, lt: str = "", desfazer: bool = False):
    if not PANEL_TOKEN or not hmac.compare_digest(token, PANEL_TOKEN):
        raise HTTPException(status_code=404, detail="not found")
    import time as _t2, firebase_writer as _fw3
    db = _fw3._get_db()
    if not db:
        return {"ok": False, "motivo": "sem db"}
    doc = db.collection("escuta_tratados").document(str(conv_id))
    if desfazer:
        doc.delete()
        return {"ok": True, "desfeito": True}
    doc.set({"conv": str(conv_id), "marcado_em": _sp_now().isoformat(timespec="seconds"),
             "ts": int(_t2.time()), "lt_marcado": lt})
    return {"ok": True}


_DBG_CRUZ = {}

@app.get("/debug_orfaos")
def _debug_cruzamento():
    import threading as _th, traceback as _tb
    def _run():
        try:
            r = _cruz.rodar_cruzamento()
            _DBG_CRUZ.clear()
            _DBG_CRUZ["ok"] = True
            _DBG_CRUZ["universo"] = len((r or {}).get("universo") or [])
            _DBG_CRUZ["buckets"] = (r or {}).get("buckets")
            _last_cruz["result"] = r
            _last_cruz["quando"] = (r or {}).get("gerado_em")
        except Exception as e:
            _DBG_CRUZ.clear()
            _DBG_CRUZ["ok"] = False
            _DBG_CRUZ["erro"] = repr(e)[:200]
            _DBG_CRUZ["tb"] = _tb.format_exc()[-1800:]
    _DBG_CRUZ.clear(); _DBG_CRUZ["ok"] = None
    _th.Thread(target=_run, daemon=True).start()
    return {"started": True}

@app.get("/debug_orfaos_res")
def _debug_cruzamento_res():
    return {"dbg": _DBG_CRUZ, "prog": _cruz.PROG}


# ======================= COLETOR UNICO (passo 2 · SPEC-Coletor-Unico 29/10) =======================
# ADITIVO: le 1x e grava o bruto (conversas/crm/vendas/meta) no Firestore + GET /saude.
# Nao altera termometro/Jarbas/painel (seguem FONTE=clinichat ate o passo 4).
import coletor as _coletor
app.include_router(_coletor.router)
try:   # 28/11: monitor financeiro dos e-mails da empresa (peca isolada, desligada por padrao: FIN_ON=0)
    import financeiro as _fin
    app.include_router(_fin.router)
except Exception as _efin:
    _fin = None
    print('[financeiro] router nao carregou:', repr(_efin)[:120], flush=True)
_coletor.registrar_extra("tintim_webhook", lambda: {"configurado": bool(TINTIM_WEBHOOK_KEY), **_TT_STATS})
import enriquecedor as _enriq
import diario as _diario
import cadencia as _cadencia
_coletor.registrar_extra("cadencia", lambda: dict(_cadencia.ST))

@app.post("/cadencia/rodar")
def rota_cadencia_rodar(enviar: bool = False, authorization: str = Header(default=""), x_idm_secret: str = Header(default="")):
    # gera/confere a cadencia de hoje (e, se enviar=true, manda o WhatsApp das atendentes) - master/segredo
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    r = _cadencia.rodar()
    if enviar:
        r["envios"] = {k: {"ok": v.get("ok"), "erro": v.get("erro")} for k, v in _cadencia.enviar_atendentes().items()}
    return r
_coletor.registrar_extra("ficha_viva", lambda: dict(_enriq.ST))

def _admin_ok(x_idm_secret: str, authorization: str) -> bool:
    # admin = segredo do Render OU login do app com master=true (Firebase ID token)
    if WEBHOOK_SECRET and x_idm_secret and hmac.compare_digest(x_idm_secret, WEBHOOK_SECRET):
        return True
    if authorization.startswith("Bearer "):
        try:
            _uid, _p = _usuario_leads(authorization)
            return _p.get("master") is True
        except HTTPException:
            return False
    return False

@app.post("/coletor/enriquecer")
def rota_enriquecer(modo: str = "poll", x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    if modo == "renota":   # 30/10: recalcula nota/fichas de todas as conversas SEM chamar a IA
        threading.Thread(target=_enriq.rodar, args=("completo", False, False), daemon=True).start()
        return {"ok": True, "iniciado": "renota"}
    threading.Thread(target=_enriq.rodar, args=(modo, modo != "completo", True), daemon=True).start()
    return {"ok": True, "iniciado": modo}

@app.post("/diario/gerar")
def rota_diario_gerar(d: str = "", x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        return _diario.gerar(d or None)
    except Exception as ex:
        import traceback as _tb
        return JSONResponse({"ok": False, "erro": repr(ex)[:300], "tb": _tb.format_exc()[-1500:]}, status_code=200)

@app.post("/diario/enviar")
def rota_diario_enviar(authorization: str = Header(default=""), x_idm_secret: str = Header(default="")):
    # gera o diario de ontem e ENVIA pelo CliniChat (o mesmo do job das 06h45)
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    r = _diario.gerar_e_enviar()
    return {"gerado": r.get("ok"), "erro_geracao": r.get("erro"), "envio": dict(_diario.ENVIO)}

@app.get("/alinhamento/previa")
def rota_alinhamento_previa(d: str = "", x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    # 27/11: previa do alinhamento por vendedora + mensagens 1 e 2 do Diario, SEM enviar e SEM gravar (master/segredo)
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    import relatorio_vendas as _rv
    r = _rv.gerar_alinhamento(d or None, gravar=False)
    return {"dia": r["dia"], "vendedoras": r["vendedoras"], "narrativa": _rv.narrativa(r["dia"])}

@app.post("/alinhamento/enviar")
def rota_alinhamento_enviar(d: str = "", x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    # 27/11: gera e envia o alinhamento (o mesmo do job das 10h30) - master/segredo
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    import relatorio_vendas as _rv
    return _rv.enviar_alinhamento(d or None)

@app.post("/diario/teste_envio")
def rota_diario_teste_envio(authorization: str = Header(default=""), x_idm_secret: str = Header(default="")):
    # 1 mensagem de teste para o numero do Diario (master/segredo). Autorizada pelo Xandao em 30/10 00h45.
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    return _diario.enviar("✅ Teste do Jarbas (IDM): este é o canal do seu Diário comercial. A partir de hoje ele chega aqui às 06h45.")

@app.get("/api/diario")
def api_diario(d: str = "", authorization: str = Header(default="")):
    # leitura do diario pelo app (gestao/master)
    _uid, _p = _usuario_leads(authorization)
    if not (_p.get("master") is True or _p.get("role") == "gestao"):
        raise HTTPException(status_code=403, detail="so gestao")
    return _diario.ler(d or None) or {"vazio": True}

@app.get("/p/{token}/diario", response_class=HTMLResponse)
def pagina_diario(token: str, d: str = ""):
    if not PANEL_TOKEN or not hmac.compare_digest(token, PANEL_TOKEN):
        raise HTTPException(status_code=404, detail="not found")
    r = _diario.ler(d or None)
    if not r:
        return HTMLResponse("<p style='font-family:sans-serif;padding:20px'>Diario ainda nao gerado para esse dia.</p>")
    import html as _h
    t = _h.escape(r.get("texto") or "")
    return HTMLResponse("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                        "<title>IDM Diario</title><body style='font-family:-apple-system,Segoe UI,sans-serif;background:#f4f6f4;"
                        "padding:16px;max-width:640px;margin:auto'><pre style='white-space:pre-wrap;background:#fff;border-radius:12px;"
                        "padding:16px;font-size:15px;line-height:1.5;box-shadow:0 1px 3px rgba(0,0,0,.08)'>" + t + "</pre>"
                        "<p style='color:#667;font-size:12px'>Previa - nada foi enviado por WhatsApp. Gerado " +
                        _h.escape(str(r.get("gerado_em"))) + "</p></body>")

@app.on_event("startup")
def _coletor_start():
    try:
        _coletor.iniciar()
    except Exception as e:
        print("[coletor] falha ao iniciar:", e, flush=True)
    # passo 3 (30/10): ficha viva + Diario em previa, no MESMO scheduler do coletor (caminho B)
    try:
        _enriq.iniciar(_coletor._SCHED)
        _diario.iniciar(_coletor._SCHED)
        _cadencia.iniciar(_coletor._SCHED)
        import etiquetas as _etq
        _etq.iniciar(_coletor._SCHED)
        try:
            import donos as _donos      # 26/11 etapa 1: dono do lead + fila + nome padrao
            _donos.iniciar(_coletor._SCHED)
            import abertura as _abert   # 26/11 etapa 2: abertura automatica em tempo real
            _abert.iniciar(_coletor._SCHED)
            import agendados as _agd     # 26/11: envios agendados (cobranca 13h30, lembretes)
            _agd.iniciar(_coletor._SCHED)
        except Exception as _ed:
            print("[donos] nao iniciou:", repr(_ed)[:120], flush=True)
        try:
            import origem_auto as _orig  # 03/12: Jarbas IDM poe a origem em todas (ORIGEM_MODO)
            _orig.iniciar(_coletor._SCHED)
        except Exception as _eo:
            print("[origem] nao iniciou:", repr(_eo)[:120], flush=True)
        try:
            if _fin is not None:
                _fin.iniciar(_coletor._SCHED)   # 28/11: monitor financeiro (FIN_ON)
        except Exception as _efi:
            print('[financeiro] nao iniciou:', repr(_efi)[:120], flush=True)
        try:
            import monitor_site as _msite   # 27/11: monitor do formulario do site (1 min, 06h-23h59)
            _msite.iniciar(_coletor._SCHED)
        except Exception as _ems:
            print("[monitor_site] nao iniciou:", repr(_ems)[:120], flush=True)
    except Exception as e:
        print("[passo3] falha ao iniciar:", e, flush=True)
    try:   # 27/11: calibracao do Jarbas (sugestao automatica + deteccao usei/ajustei/descartei + resultado)
        import calibracao as _calib
        _calib.iniciar(_coletor._SCHED, lambda: _TERM.get("result"), _cruz.contexto_ce)
        import calib_semana as _cals     # 28/11: backfill + resumo de segunda 07h + previa
        _cals.iniciar(_coletor._SCHED)
        import transcricao as _transcr   # 28/11: audios novos -> texto (OpenAI se houver chave, senao CE)
        _transcr.iniciar()
    except Exception as _ec:
        print("[calib] nao iniciou:", repr(_ec)[:120], flush=True)
    # 30/10: radar (msg nova -> termometro na hora) + ciclos proprios (nao dependem de alguem com o painel aberto)
    try:
        _coletor.NOVIDADE_HOOKS.append(_radar_termometro)
        if _coletor._SCHED is not None:
            _coletor._SCHED.add_job(lambda: _rodar_cruzamento("poll"), "interval", minutes=10)
            _coletor._SCHED.add_job(lambda: _rodar_termometro("poll"), "interval", minutes=2)
        # o _startup antigo (que carregava o universo salvo) nao esta registrado: carrega aqui, senao o
        # termometro fica parado ate o 1o cruzamento completo terminar a cada deploy
        threading.Timer(8, _carregar_universo_firestore).start()
        threading.Timer(30, lambda: _rodar_termometro("startup")).start()
        print("[radar] ligado: conversas 1 min -> termometro; cruzamento 10 min; termometro 2 min", flush=True)
    except Exception as e:
        print("[radar] falha ao ligar:", e, flush=True)

_RADAR = {"ultimo": None, "novos": 0, "atualizados": 0, "erro": None}

def _radar_termometro(ccs):
    """Chamado pelo coletor a cada ciclo de 1 min com as conversas que tiveram mensagem nova.
    Atualiza o universo do cruzamento (lead novo entra; lead existente ganha a data da ultima msg)
    e roda o termometro na hora — sem esperar o cruzamento de 10 min."""
    if not ccs:
        return
    res = _last_cruz.get("result") or {}
    uni = res.get("universo")
    if uni is None:
        return
    idx = {str(u.get("conv")): u for u in uni}
    novos = atual = 0
    for c in ccs:
        try:
            cid = str(c.get("conversationId") or "")
            if not cid:
                continue
            ct = c.get("contact") or {}
            lt = _cruz._lt_conv(c)
            de = _cruz._de_conv(c)
            u = idx.get(cid)
            if u:
                if lt and lt != u.get("lt"):
                    u["lt"] = lt; u["de"] = de; atual += 1
                continue
            f = _cruz._fone(ct.get("phone") or c.get("identifier"))
            if not f:
                continue
            msg = (_cruz._primeira_msg(cid) or "").lower()
            if msg and (_cruz._RUIDO.search(msg) or _cruz._FORN.search(msg)):
                continue
            nv = {"conv": cid, "nome": ct.get("name"), "telefone": ct.get("phone") or c.get("identifier"),
                  "lt": lt, "de": de, "radar": True,
                  "criado": (c.get("createdAt") or (c.get("conversation") or {}).get("createdAt") or "")[:10],
                  "identidade": _cruz.classifica_identidade(f, ct.get("name")), "situacao": _cruz.situacao_lead(f)}
            uni.append(nv); idx[cid] = nv; novos += 1
        except Exception as e:
            _RADAR["erro"] = repr(e)[:120]
    _RADAR.update({"ultimo": _sp_now().isoformat(timespec="seconds"), "novos": _RADAR["novos"] + novos,
                   "atualizados": _RADAR["atualizados"] + atual})
    if novos or atual:
        print("[radar] novos=%d atualizados=%d -> termometro" % (novos, atual), flush=True)
        threading.Thread(target=lambda: _rodar_termometro("radar"), daemon=True).start()

_REFRESH = {"t": 0.0}

def _refresh_crm_rapido():
    """Depois de um 'Ja fiz': re-le o CRM agora (debounce 45 s) e recalcula o termometro."""
    import time as _tm
    if _tm.time() - _REFRESH["t"] < 45:
        return
    _REFRESH["t"] = _tm.time()
    def _run():
        try:
            _rodar_cruzamento("tratado")
        finally:
            _rodar_termometro("tratado")
    threading.Thread(target=_run, daemon=True).start()


# ======================= PAINEL DE LEADS DENTRO DO IDM (login do app, sem link secreto) =======================
# 30/10/2026. ADITIVO. O painel continua sendo o MESMO arquivo (painel_leads.html); em /app/leads ele roda
# dentro de um iframe do app IDM (Netlify) e recebe o Firebase ID token do app por postMessage.
# As rotas /api/leads/* conferem o token + a funcao do usuario (users/{uid}) e reusam as mesmas funcoes
# do painel por token (/p/{token}/...), entao o comportamento e identico.
import json
IDM_ORIGIN = os.environ.get("IDM_APP_ORIGIN", "https://instituto-mafra-sistema.netlify.app")
_LEADS_ROLES = [r.strip() for r in os.environ.get("LEADS_ROLES", "gestao,comercial,social_seller,avaliadora,recepcao").split(",") if r.strip()]
_USR_CACHE = {}

def _usuario_leads(authorization: str):
    """Valida o Firebase ID token e a funcao do usuario. Retorna (uid, perfil) ou levanta 401/403."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="login necessario")
    tok = authorization[7:].strip()
    try:
        from firebase_admin import auth as _fbauth
        db = _fw._get_db()  # garante o app firebase inicializado
        dec = _fbauth.verify_id_token(tok)
    except Exception:
        raise HTTPException(status_code=401, detail="login invalido ou expirado")
    uid = dec.get("uid")
    import time as _tu
    c = _USR_CACHE.get(uid)
    if c and _tu.time() - c[0] < 300:
        perfil = c[1]
    else:
        perfil = {}
        try:
            d = db.collection("users").document(uid).get() if db else None
            perfil = (d.to_dict() or {}) if (d is not None and d.exists) else {}
        except Exception:
            perfil = {}
        _USR_CACHE[uid] = (_tu.time(), perfil)
    ok = perfil.get("master") is True or perfil.get("role") in _LEADS_ROLES or perfil.get("acessoComercial") is True
    if not ok:
        raise HTTPException(status_code=403, detail="seu usuario nao tem acesso ao painel de leads")
    return uid, perfil

def _usuario_mkt(authorization: str):
    """Como _usuario_leads, mas aceita tambem a funcao 'marketing' (agencia: so a aba Marketing)."""
    try:
        return _usuario_leads(authorization)
    except HTTPException as e:
        if e.status_code != 403:
            raise
    from firebase_admin import auth as _fbauth
    dec = _fbauth.verify_id_token(authorization[7:].strip())
    perfil = (_USR_CACHE.get(dec.get("uid")) or (0, {}))[1]
    if perfil.get("role") == "marketing":
        return dec.get("uid"), perfil
    raise HTTPException(status_code=403, detail="sem acesso ao painel de marketing")

def _eh_gestao(p):
    return p.get("master") is True or p.get("role") == "gestao"

@app.get("/app/leads", response_class=HTMLResponse)
def app_leads():
    # Casca do painel para o iframe do IDM. Sem dado nenhum: os dados so vem pelas /api/leads/* com login.
    import os as _os
    _p = _os.path.join(_os.path.dirname(__file__), "painel_leads.html")
    with open(_p, encoding="utf-8") as _f:
        html_ = _f.read()
    inj = '<script>window.IDM_APP=1;window.IDM_ORIGIN=%s;</script>' % json.dumps(IDM_ORIGIN)
    html_ = html_.replace("<head>", "<head>" + inj, 1) if "<head>" in html_ else inj + html_
    return HTMLResponse(html_, headers={"Content-Security-Policy": "frame-ancestors " + IDM_ORIGIN,
                                        "Cache-Control": "no-store"})

@app.get("/api/leads/termometro.json")
def api_leads_termometro(authorization: str = Header(default="")):
    _uid, _p = _usuario_leads(authorization)
    _maybe_tick()
    return {"ok": True, "quando": _TERM["quando"], "result": _TERM["result"],
            "eu": {"gestao": bool(_p.get("master") is True or _p.get("role") == "gestao"), "master": _p.get("master") is True}}

_TIPOS_FORA = {"fornecedor_parceiro": "Fornecedor / parceiro", "equipe_interna": "Equipe", "teste_interno": "Teste", "spam": "Spam"}

@app.post("/api/leads/tipo")
def api_leads_tipo(telefone: str, tipo: str, authorization: str = Header(default="")):
    """Botao 'Nao e lead' (so gestao/master): marca o contato como fornecedor/equipe/teste/spam.
    tipo=lead desfaz. Sai do termometro, da cadencia e do Diario; a IA nao sobrescreve."""
    uid, perfil = _usuario_leads(authorization)
    if not (perfil.get("master") is True or perfil.get("role") == "gestao"):
        raise HTTPException(status_code=403, detail="so a gestao")
    if tipo not in _TIPOS_FORA and tipo != "lead":
        raise HTTPException(status_code=400, detail="tipo invalido")
    fk = _cruz._fone(telefone)
    if not fk:
        raise HTTPException(status_code=400, detail="telefone invalido")
    db = _fw._get_db()
    ref = db.collection("escuta_tipo_manual").document(fk)
    if tipo == "lead":
        ref.delete()
        db.collection("escuta_leads").document(fk).set({"tipo_manual": False}, merge=True)
    else:
        ref.set({"tipo": tipo, "por_uid": uid, "por_nome": perfil.get("name"), "em": _sp_now().isoformat(timespec="seconds")})
        db.collection("escuta_leads").document(fk).set({"tipo_contato": tipo, "tipo_manual": True}, merge=True)
    _FICHAS_T["t"] = 0.0     # invalida o cache: o termometro aplica na proxima passada
    threading.Thread(target=lambda: _rodar_termometro("tipo"), daemon=True).start()
    return {"ok": True, "fone": fk, "tipo": tipo}

@app.get("/api/leads/analise")
def api_leads_analise(conv_id: str, nome: str = "", temperatura: str = "", identidade: str = "",
                      telefone: str = "", authorization: str = Header(default="")):
    uid, perfil = _usuario_leads(authorization)
    r = painel_analise(PANEL_TOKEN, conv_id, nome, temperatura, identidade, telefone)
    try:   # 27/11 calibracao: quem abriu o lead no termometro (sobre a sugestao vigente)
        if isinstance(r, dict) and r.get("ok"):
            import calibracao as _calib
            _calib.registrar_uso(conv_id, "abriu", uid, perfil.get("name"))
    except Exception as _eu:
        print("[calib] abriu erro:", repr(_eu)[:100], flush=True)
    return r

@app.post("/api/leads/uso")
def api_leads_uso(conv_id: str, evento: str, authorization: str = Header(default="")):
    """27/11 calibracao: clique em 'Copiar mensagem' (evento=copiou). Sem esforco da vendedora."""
    uid, perfil = _usuario_leads(authorization)
    if evento not in ("copiou",):
        raise HTTPException(status_code=400, detail="evento invalido")
    import calibracao as _calib
    return _calib.registrar_uso(conv_id, evento, uid, perfil.get("name"))

@app.post("/api/leads/feedback")
def api_leads_feedback(conv_id: str, voto: int, motivo: str = "", texto: str = "", authorization: str = Header(default="")):
    """28/11: 👍/👎 opcional da vendedora sobre a sugestao do Jarbas (+ motivo rapido e texto livre opcional)."""
    uid, perfil = _usuario_leads(authorization)
    import calibracao as _calib
    return _calib.registrar_feedback(conv_id, 1 if voto else 0, motivo, texto, uid, perfil.get("name"))

_SONDA = {"t": 0.0}
@app.get("/calibracao/sonda_audio")
def calibracao_sonda_audio():
    """28/11: descobre como a CliniChat serve o arquivo de audio. So formato/status, sem dado. 1x a cada 3 min."""
    import time as _tm, calib_semana as _cals
    if _tm.time() - _SONDA["t"] < 180:
        return _cals.ST.get("sonda_audio") or {"aguarde": True}
    _SONDA["t"] = _tm.time()
    return {"filepath": _cals.sonda_audio(), "media": _cals.sonda_media()}

@app.get("/calibracao/teste_audio")
def calibracao_teste_audio():
    """28/11: baixa audios do banco (recente e antigo) e reporta so status/tamanho/idade/host. 1x a cada 3 min."""
    import time as _tm, calib_semana as _cals
    if _tm.time() - _SONDA["t"] < 180:
        return _cals.ST.get("teste_audio") or {"aguarde": True}
    _SONDA["t"] = _tm.time()
    return _cals.teste_audio()

@app.get("/calibracao/previa_status")
def calibracao_previa_status():
    """28/11: estado da previa e do lote (sem nomes): datas, contagens, envio."""
    db = _fw._get_db()
    g = lambda c, d: (db.collection(c).document(d).get().to_dict() or {})
    pv = g("calib_estado", "previa_28nov"); lt = g("calib_estado", "backfill_lote")
    rm = g("calib_estado", "resumo_manual_29nov"); pw = g("calib_estado", "propostas_whats")
    out = {"previa": {k: pv.get(k) for k in ("estado", "inicio", "fim", "r", "envio", "erro")},
           "lote": {k: lt.get(k) for k in ("estado", "enviado_em", "n", "cortados_pelo_teto", "gravados", "custo_usd", "coletado_em")},
           "resumo_manual": rm, "propostas_whats": {k: pw.get(k) for k in ("semana", "atual", "enviado_em", "ultimo_lido")}}
    try:
        docs = [d for d in db.collection("jarbas_calibracao").stream()]
        out["resumos"] = [{"semana": d.id, "previa": (d.to_dict() or {}).get("previa"), "gerado_em": (d.to_dict() or {}).get("gerado_em"),
                           "total": ((d.to_dict() or {}).get("numeros") or {}).get("total"),
                           "classe": ((d.to_dict() or {}).get("numeros") or {}).get("classe"),
                           "erro_q": ((d.to_dict() or {}).get("qualitativo") or {}).get("erro"),
                           "n_propostas": len((d.to_dict() or {}).get("propostas") or []),
                           "tam_texto": len((d.to_dict() or {}).get("texto") or "")} for d in docs]
    except Exception as e:
        out["resumos_erro"] = repr(e)[:100]
    return out

@app.get("/calibracao/teste_rotas_ce")
def calibracao_teste_rotas_ce():
    """28/11: testa baixar midia e transcrever pelo proprio CE (1 audio recente + 1 antigo). So status/tamanhos."""
    import time as _tm, calib_semana as _cals
    if _tm.time() - _SONDA["t"] < 180:
        return _cals.ST.get("teste_rotas_ce") or {"aguarde": True}
    _SONDA["t"] = _tm.time()
    return _cals.teste_rotas_ce()

def _so_master(authorization):
    uid, perfil = _usuario_leads(authorization)
    if perfil.get("master") is not True:
        raise HTTPException(status_code=403, detail="só o master")
    return uid, perfil

@app.get("/api/calibracao")
def api_calibracao(authorization: str = Header(default="")):
    """28/11: aba Calibracao (so master): resumos semanais, propostas e versoes do cerebro."""
    _so_master(authorization)
    import calib_semana as _cals
    return _cals.listar()

@app.post("/api/calibracao/decidir")
def api_calibracao_decidir(semana: str, i: int, acao: str, authorization: str = Header(default="")):
    uid, perfil = _so_master(authorization)
    if acao not in ("aprovar", "recusar"):
        raise HTTPException(status_code=400, detail="acao invalida")
    import calib_semana as _cals
    return _cals.decidir(semana, i, acao, perfil.get("name") or uid)

@app.post("/api/calibracao/ativar")
def api_calibracao_ativar(versao: str, authorization: str = Header(default="")):
    uid, perfil = _so_master(authorization)
    import calib_semana as _cals
    return _cals.ativar(versao, perfil.get("name") or uid)

@app.get("/calibracao/diag_audio")
def calibracao_diag_audio():
    """28/11: diagnostico dos audios com 'Invalid URL' (so formato). 1x a cada 3 min."""
    import time as _tm, calib_semana as _cals
    if _tm.time() - _SONDA["t"] < 180:
        return _cals.ST.get("diag_audio") or {"aguarde": True}
    _SONDA["t"] = _tm.time()
    return _cals.diag_audio_invalido()

_APQ = {"rodando": False, "r": None}
@app.get("/calibracao/audios_por_quem")
def calibracao_audios_por_quem(dias: int = 30):
    """Calcula em segundo plano (demora) e devolve o ultimo resultado."""
    if not _APQ["rodando"] and _APQ["r"] is None:
        _APQ["rodando"] = True
        def _run():
            try:
                _APQ["r"] = _audios_por_quem(dias)
            except Exception as e:
                _APQ["r"] = {"erro": repr(e)[:120]}
            _APQ["rodando"] = False
        threading.Thread(target=_run, daemon=True).start()
    return _APQ

def _audios_por_quem(dias=30):
    """29/11: audios dos ultimos N dias por quem mandou (lead/equipe) x tem transcricao. So contagens."""
    import datetime as _d
    from collections import Counter as _C
    db = _fw._get_db()
    corte = (_d.datetime.utcnow() - _d.timedelta(days=dias)).strftime("%Y-%m-%dT%H:%M")
    meses = sorted({(_d.datetime.utcnow() - _d.timedelta(days=k)).strftime("%Y-%m") for k in (0, dias)})
    c = _C()
    for dref in [d.reference for d in db.collection("escuta_conversas").select([]).stream()]:
        for mes in meses:
            for m in list(dref.collection("msgs_" + mes).where("tipo", "in", ["audio", "ptt", "voice"]).stream()):
                x = m.to_dict() or {}
                if str(x.get("data") or "") < corte:
                    continue
                tem = bool((x.get("transcricao") or "").strip())
                semana = "ate_7d" if str(x.get("data") or "") >= (_d.datetime.utcnow() - _d.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M") else "8_a_%dd" % dias
                c["%s|%s|%s" % (x.get("de"), "com_texto" if tem else "sem_texto", semana)] += 1
    return dict(sorted(c.items()))

_EXE = {"rodando": False, "r": None}
@app.get("/calibracao/exemplos_erro")
def calibracao_exemplos_erro(t: str = "", k: str = "p_avaliacao", n: int = 6, novo: int = 0):
    """29/11: exemplos reais por tipo de erro da semana (com conversa). Protegido por token de uso unico do Jarbas."""
    import hashlib as _h
    if _h.sha256(t.encode()).hexdigest() != "d8eb5d0e31d21322561a05213a2986ffd0a9ec3c6cef679ee9e36ee93428d52c":
        raise HTTPException(status_code=404)
    if novo:
        _EXE["r"] = None
    if not _EXE["rodando"] and _EXE["r"] is None:
        _EXE["rodando"] = True
        def _run():
            try:
                _EXE["r"] = _exemplos_erro(k, n)
            except Exception as e:
                import traceback as _tb
                _EXE["r"] = {"erro": repr(e)[:200], "tb": _tb.format_exc()[-1500:]}
            _EXE["rodando"] = False
        threading.Thread(target=_run, daemon=True).start()
    return _EXE

def _exemplos_erro(k, n):
    import datetime as _d
    import calib_semana as _cs, calibracao as _c
    db = _fw._get_db()
    ini, fim = _d.date(2026, 11, 23), _d.date(2026, 11, 29)
    sug = [d.to_dict() or {} for d in db.collection("jarbas_sugestoes").where("sugerido_dia", ">=", ini.isoformat())
           .where("sugerido_dia", "<=", fim.isoformat()).stream()]
    leads = _cs._leads()
    fones = sorted({s.get("fone") for s in sug if s.get("fone")})
    out, tot = [], 0
    ini_t = _d.datetime(2026, 11, 20, 3, 0, tzinfo=_d.timezone.utc)
    for f in fones:
        l = leads.get(f)
        if not l or k not in _cs._erros_lead(l):
            continue
        tot += 1
        sit, est = _cs._situacao_hoje(f)
        perdido = sit == "perdido" or (sit in ("andamento", "sem_oportunidade") and float(l.get("horas_desde_ultima") or 0) > 72)
        if len(out) >= n:
            continue
        ia = l.get("ia") or {}
        orc = []
        for d in db.collection("escuta_vendas").where("fone", "==", f).limit(10).stream():
            v = d.to_dict() or {}
            orc.append({"status": v.get("status"), "valor": int(v.get("valor_centavos") or 0) // 100, "desc": str(v.get("descricao") or "")[:80], "data": str(v.get("data") or v.get("criado_em") or "")[:10]})
        msgs = [{"de": m.get("de"), "data": str(m.get("data") or "")[:16], "txt": ((m.get("texto") or "") or ("[audio] " + (m.get("transcricao") or "")) if (m.get("texto") or m.get("transcricao")) else "[" + str(m.get("tipo")) + "]")[:350]}
                for m in _c._msgs_fone(f, ini_t)]
        out.append({"nome": l.get("nome"), "vendedora": next((s.get("vendedora") for s in sug if s.get("fone") == f and s.get("vendedora")), None),
                    "situacao": sit, "estagio": est, "contado_como_perdido": perdido, "horas_desde_ultima": l.get("horas_desde_ultima"),
                    "criterios": l.get("nota_criterios") or ia.get("criterios"), "falhas_ia": ia.get("abordagem_falhas"),
                    "resumo_ia": str(ia.get("resumo") or ia.get("diagnostico") or "")[:400], "orcamentos": orc, "msgs": msgs[-25:]})
    return {"k": k, "total_com_erro": tot, "exemplos": out}

def _tok_ok(t):
    import hashlib as _h
    if _h.sha256((t or "").encode()).hexdigest() != "d8eb5d0e31d21322561a05213a2986ffd0a9ec3c6cef679ee9e36ee93428d52c":
        raise HTTPException(status_code=404)

@app.get("/calibracao/semana_texto")
def calibracao_semana_texto(t: str = "", semana: str = "2026-11-23"):
    """29/11: texto do resumo e das propostas como vao chegar no WhatsApp (para validar antes de enviar)."""
    _tok_ok(t)
    import calib_semana as _cs
    db = _fw._get_db()
    doc = db.collection("jarbas_calibracao").document(semana).get().to_dict() or {}
    props = doc.get("propostas") or []
    est = db.collection("calib_estado").document("refazer_v8_30nov").get().to_dict() or {}
    return {"job": est, "texto": doc.get("texto"), "propostas": [_cs.texto_proposta(semana, props, i) for i in range(len(props))],
            "erros": (doc.get("numeros") or {}).get("erros")}

@app.post("/calibracao/enviar_semana")
def calibracao_enviar_semana(t: str = "", semana: str = "2026-11-23"):
    _tok_ok(t)
    import calib_semana as _cs
    return _cs.enviar_semana(semana)

_QM = {"rodando": False, "r": None}
@app.get("/calibracao/quem_mandou")
def calibracao_quem_mandou(t: str = "", novo: int = 0):
    """29/11: nomes de quem mandou as mensagens da equipe nos casos de erro da semana (para o 'outra pessoa')."""
    _tok_ok(t)
    if novo:
        _QM["r"] = None
    if not _QM["rodando"] and _QM["r"] is None:
        _QM["rodando"] = True
        def _run():
            try:
                import datetime as _d, calib_semana as _cs, calib_analise as _ca, calibracao as _c
                from collections import Counter as _C
                N = _cs.numeros(_d.date(2026, 11, 23), _d.date(2026, 11, 29))
                out, geral = {}, _C()
                for k, cs in N["_casos_erro"].items():
                    pass
                # todos os casos (nao so exemplos): refaz por fone
                for f, ms in N["_convs"].items():
                    cnt = _C((m.get("remetente") or "?") for m in ms if m["de"] == "equipe" and m["_t"] > _d.datetime(2026, 10, 30, tzinfo=_d.timezone.utc))
                    if N["_donos"].get(f) is None and cnt:
                        out[(N["_leads"].get(f) or {}).get("nome") or f[-4:]] = dict(cnt.most_common(4))
                    geral.update(cnt)
                _QM["r"] = {"sem_dona": out, "geral": dict(geral.most_common(15))}
            except Exception as e:
                import traceback as _tb
                _QM["r"] = {"erro": repr(e)[:200], "tb": _tb.format_exc()[-1200:]}
            _QM["rodando"] = False
        threading.Thread(target=_run, daemon=True).start()
    return _QM

_COLS = {"rodando": False, "r": None}
@app.get("/calibracao/colecoes")
def calibracao_colecoes(t: str = "", novo: int = 0):
    """29/11: colecoes do Firestore com quantidade de documentos (para conferir o que outra frente gravou)."""
    _tok_ok(t)
    if novo:
        _COLS["r"] = None
    if not _COLS["rodando"] and _COLS["r"] is None:
        _COLS["rodando"] = True
        def _run():
            try:
                db = _fw._get_db()
                out = {}
                for c in db.collections():
                    try:
                        n = c.count().get()[0][0].value
                    except Exception as e:
                        n = "?" + repr(e)[:40]
                    out[c.id] = n
                _COLS["r"] = out
            except Exception as e:
                _COLS["r"] = {"erro": repr(e)[:200]}
            _COLS["rodando"] = False
        threading.Thread(target=_run, daemon=True).start()
    return _COLS

@app.get("/calibracao/status")
def calibracao_status():
    """27/11: estado da calibracao do Jarbas (so contagens, sem PII)."""
    import calibracao as _calib
    out = _calib.status()
    try:
        import transcricao as _transcr
        out["transcricao"] = _transcr.status()
    except Exception as _e:
        out["transcricao"] = {"erro": repr(_e)[:100]}
    try:
        import calib_semana as _cals
        out["semana"] = _cals.status()
    except Exception as _e:
        out["semana"] = {"erro": repr(_e)[:100]}
    return out

@app.post("/api/leads/tratar")
def api_leads_tratar(conv_id: str, lt: str = "", desfazer: bool = False, authorization: str = Header(default="")):
    uid, perfil = _usuario_leads(authorization)
    r = painel_tratar(PANEL_TOKEN, conv_id, lt, desfazer)
    _refresh_crm_rapido()
    try:  # registra QUEM marcou (auditoria da conduta)
        db = _fw._get_db()
        if db and not desfazer:
            db.collection("escuta_tratados").document(str(conv_id)).set(
                {"por_uid": uid, "por_nome": perfil.get("name")}, merge=True)
    except Exception:
        pass
    return r


# ======================= FICHAS (validacao das categorias - rascunho) =======================
# 30/10: pagina so-leitura para o Xandao validar o rascunho das categorias com casos reais.
@app.get("/p/{token}/fichas", response_class=HTMLResponse)
def pagina_fichas(token: str, f: str = "", limite: int = 80):
    if not PANEL_TOKEN or not hmac.compare_digest(token, PANEL_TOKEN):
        raise HTTPException(status_code=404, detail="not found")
    import html as _h
    db = _fw._get_db()
    if not db:
        return HTMLResponse("sem banco")
    rows = [d.to_dict() or {} for d in db.collection("escuta_leads").stream()]
    rows = [r for r in rows if isinstance(r.get("ia"), dict) and r.get("identidade") != "sem_telefone"]
    def _lst(v):
        if v is None: return []
        if isinstance(v, (list, tuple)): return [str(x) for x in v if x is not None and not isinstance(x, dict)]
        return [str(v)]
    if f:
        fl = f.lower()
        rows = [r for r in rows if fl in json.dumps(r.get("ia"), ensure_ascii=False).lower() or fl in (r.get("origem") or "").lower()
                or fl in (r.get("identidade") or "")]
    rows.sort(key=lambda r: str(r.get("ultima_msg_em") or ""), reverse=True)
    from collections import Counter as _C
    cs, cc, ci, cn = _C(), _C(), _C(), _C()
    for r in rows:
        ia = r["ia"]
        cs.update(_lst(ia.get("servicos"))); cc.update(_lst(ia.get("cirurgias_origem")))
        ci.update([str(ia.get("intencao"))]); cn.update([str(ia.get("abordagem_nota"))])
    def top(c): return " · ".join("%s <b>%d</b>" % (_h.escape(str(k)), v) for k, v in c.most_common(12))
    e = lambda x: _h.escape(str(x if x is not None else ""))
    trs = []
    for r in rows[:max(1, min(limite, 500))]:
      try:
        ia = r["ia"]
        _ms = ia.get("momentos") if isinstance(ia.get("momentos"), list) else []
        mom = "; ".join(("%s: “%s”" % (m.get("tipo"), str(m.get("trecho") or "")[:60])) if isinstance(m, dict) else str(m) for m in _ms)
        _cd = r.get("conduta") or {}
        _nt = r.get("nota")
        trs.append("<tr><td><b>%s</b><br><small>%s · %s</small><br><small><b>%s</b></small></td><td>%s</td><td>%s</td><td>%s</td><td>%s<br><small>%s</small><br><b>%s</b> <small>%s</small></td>"
                   "<td><small>%s</small></td><td><small>%s</small></td><td><small>%s</small></td></tr>" % (
                       e(r.get("nome") or r.get("fone")), e(r.get("identidade")), e(r.get("origem")), e(r.get("tipo_contato") or ""),
                       e(", ".join(_lst(ia.get("servicos")))), e(", ".join(_lst(ia.get("cirurgias_origem")))), e(ia.get("intencao")),
                       e(ia.get("abordagem_nota")), e(", ".join(x for x in _lst(ia.get("abordagem_falhas")) if x != "nenhuma")),
                       e(("nota %s/6" % str(_nt).replace(".", ",")) if _nt is not None else ""), e(_cd.get("atendente") or ""),
                       e(mom), e(ia.get("resumo")), e(", ".join(_lst(r.get("furos"))))))
      except Exception as _ex:
        trs.append("<tr><td colspan=8><small>(linha com dado irregular: %s)</small></td></tr>" % e(repr(_ex)[:80]))
    page = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>IDM Fichas (rascunho)</title>"
            "<style>body{font-family:-apple-system,Segoe UI,sans-serif;margin:0;padding:14px;background:#f4f6f4;color:#17201c}"
            "h1{font-size:20px;margin:0 0 4px}.k{background:#fff;border-radius:10px;padding:10px 12px;margin:8px 0;font-size:13px;line-height:1.6}"
            "table{border-collapse:collapse;width:100%%;background:#fff;font-size:13px}td,th{border-bottom:1px solid #e3e7e3;padding:7px;vertical-align:top;text-align:left}"
            "th{background:#eef2ef;position:sticky;top:0}.wrap{overflow-x:auto}form{margin:8px 0}input{padding:7px;border:1px solid #ccd;border-radius:8px;width:240px}</style>"
            "<h1>Fichas — categorias v1 (%d com análise)</h1>"
            "<div style='color:#5e6b64;font-size:12px'>Só leitura. Para validar a lista e a régua. Fechou/não fechou nunca vem da IA.</div>"
            "<form><input name=f value='%s' placeholder='filtrar: abdominoplastia, laser, com_falhas, Tráfego...'> <button>filtrar</button></form>"
            "<div class=k><b>Serviços:</b> %s<br><b>Cirurgias de origem:</b> %s<br><b>Intenção:</b> %s<br><b>Abordagem:</b> %s</div>"
            "<div class=wrap><table><tr><th>Pessoa</th><th>Serviço</th><th>Cirurgia</th><th>Intenção</th><th>Abordagem</th><th>Momentos-chave</th><th>Resumo</th><th>Furos (regra)</th></tr>%s</table></div>"
            ) % (len(rows), e(f), top(cs), top(cc), top(ci), top(cn), "".join(trs))
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


# ======================= EQUIPE: notas de abordagem (gestao) =======================
@app.get("/app/equipe", response_class=HTMLResponse)
def app_equipe():
    import os as _os
    with open(_os.path.join(_os.path.dirname(__file__), "equipe.html"), encoding="utf-8") as _f:
        html_ = _f.read()
    inj = '<script>window.IDM_APP=1;window.IDM_ORIGIN=%s;</script>' % json.dumps(IDM_ORIGIN)
    html_ = html_.replace("<head>", "<head>" + inj, 1)
    return HTMLResponse(html_, headers={"Content-Security-Policy": "frame-ancestors " + IDM_ORIGIN, "Cache-Control": "no-store"})

@app.get("/api/equipe")
def api_equipe(dias: int = 7, authorization: str = Header(default="")):
    _uid, _p = _usuario_leads(authorization)
    if not (_p.get("master") is True or _p.get("role") == "gestao"):
        raise HTTPException(status_code=403, detail="so gestao")
    import datetime as _d
    from collections import defaultdict as _dd
    db = _fw._get_db()
    hoje = _sp_now().date()
    de = (hoje - _d.timedelta(days=max(1, min(dias, 90)))).isoformat()
    ate = (hoje - _d.timedelta(days=1)).isoformat() if dias == 1 else hoje.isoformat()
    def dia_sp(v):
        try:
            x = _d.datetime.fromisoformat(str(v).replace("Z", "+00:00")[:19])
            return (x - _d.timedelta(hours=3)).date().isoformat()
        except Exception:
            return None
    rows = []
    for d in db.collection("escuta_leads").stream():
        l = d.to_dict() or {}
        if l.get("nota") is None or l.get("tipo_contato") not in ("lead", "cliente"):
            continue
        at = ((l.get("conduta") or {}).get("atendente") or "").strip()
        ds = dia_sp(l.get("ultima_msg_em"))
        if not at or not ds or ds < de or ds > ate:
            continue
        rows.append((at.split()[0], ds, float(l["nota"]), l.get("nota_criterios") or {}, l))
    por = _dd(list); dia = _dd(lambda: _dd(list)); crit = _dd(lambda: _dd(lambda: [0, 0]))
    for at, ds, n, cr, l in rows:
        por[at].append(n); dia[at][ds].append(n)
        for k, v in cr.items():
            if v in ("sim", "nao"):
                c = crit[k][at]; c[1] += 1; c[0] += (v == "sim")
    atend = []
    for at, ns in por.items():
        pior = None; piorv = 2
        for k, m in crit.items():
            if at in m and m[at][1]:
                r = m[at][0] / m[at][1]
                if r < piorv:
                    piorv, pior = r, k
        atend.append({"atendente": at, "media": round(sum(ns) / len(ns), 1), "conversas": len(ns), "pior": pior,
                      "por_dia": [{"dia": k, "media": round(sum(v) / len(v), 1)} for k, v in sorted(dia[at].items())]})
    atend.sort(key=lambda x: -x["conversas"])
    criterios = []
    for k, m in crit.items():
        tot = sum(v[1] for v in m.values()); ok = sum(v[0] for v in m.values())
        criterios.append({"criterio": k, "equipe": (ok / tot) if tot else 0,
                          "por": {a: (v[0] / v[1]) for a, v in m.items() if v[1]}})
    criterios.sort(key=lambda x: x["equipe"])
    piores = sorted(rows, key=lambda r: r[2])[:15]
    piores = [{"nome": r[4].get("nome") or r[4].get("fone"), "atendente": r[0], "dia": r[1], "nota": r[2],
               "faltou": [k for k, v in r[3].items() if v == "nao"], "resumo": ((r[4].get("ia") or {}).get("resumo") or "")[:260]}
              for r in piores]
    cad = {}
    try:
        c = db.collection("escuta_cadencia").document(hoje.isoformat()).get()
        o = db.collection("escuta_cadencia").document((hoje - _d.timedelta(days=1)).isoformat()).get()
        cad = {"por_dono": (c.to_dict() or {}).get("por_dono") if c.exists else None,
               "ontem": ((o.to_dict() or {}).get("conferencia") if o.exists else None)}
    except Exception:
        pass
    return {"de": de, "ate": ate, "total": len(rows), "atendentes": atend, "criterios": criterios, "piores": piores, "cadencia": cad}


# ======================= DIAG (30/10): proximo passo / agenda / campos do CRM =======================
@app.get("/admin/proximo_passo")
def admin_proximo_passo(fone: str = "", x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    f = _cruz._fone(fone) if fone else ""
    out = {"radar": _RADAR, "agenda": {"n": _cruz._AGENDA.get("n"), "fones": len(_cruz._AGENDA.get("fones") or {}),
                                        "erro": _cruz._AGENDA.get("erro"), "meta": _cruz._AGENDA.get("meta"),
                                        "paginas": _cruz._AGENDA.get("paginas")},
           "indice_fones": len(_cruz._OPP_POR_FONE),
           "termometro": {"quando": _TERM.get("quando"), "erro": _TERM.get("erro"), "erro_em": _TERM.get("erro_em"),
                          "tb": _TERM.get("erro_tb"), "travado": _term_lock.locked(), "ultimo_tick": _LAST_TICK.get("term")},
           "cruzamento": {"quando": _last_cruz.get("quando"), "erro": _last_cruz.get("erro"), "travado": _cruz_lock.locked(),
                          "universo": len(((_last_cruz.get("result") or {}).get("universo")) or [])}}
    if f:
        out["fone"] = f
        out["proximo_passo"] = _cruz.proximo_passo(f)
        try:
            for _u in ((_last_cruz.get("result") or {}).get("universo") or []):
                if _cruz._fone(_u.get("telefone")) == f:
                    out["ultima_msg"] = _cruz.ultima_do_lead(_u.get("conv"), _u.get("lt"))
                    out["universo_item"] = {k: _u.get(k) for k in ("conv", "lt", "de", "identidade", "situacao")}
                    break
        except Exception as _e:
            out["ultima_msg_erro"] = repr(_e)[:120]
        out["opps_indice"] = _cruz._OPP_POR_FONE.get(f)
        try:
            db = _fw._get_db()
            amostra = []
            for d in db.collection(os.environ.get("ESCUTA_CRM_COLL", "escuta_crm")).where("fone", "==", f).limit(3).stream():
                raw = json.loads((d.to_dict() or {}).get("raw") or "{}")
                amostra.append({"chaves": sorted(raw.keys()),
                                "notas_campos": {k: (str(raw.get(k))[:400]) for k in raw if any(w in k.lower() for w in ("note", "obs", "comment", "annot", "histor", "activit", "timeline"))},
                                "tasks": raw.get("tasks")})
            out["crm_raw"] = amostra
        except Exception as e:
            out["crm_raw_erro"] = repr(e)[:160]
    else:
        # amostra geral: quais chaves de 'notas' existem em qualquer oportunidade
        try:
            db = _fw._get_db()
            ch = {}
            n = 0
            for d in db.collection(os.environ.get("ESCUTA_CRM_COLL", "escuta_crm")).limit(80).stream():
                raw = json.loads((d.to_dict() or {}).get("raw") or "{}")
                n += 1
                for k, v in raw.items():
                    if any(w in k.lower() for w in ("note", "obs", "comment", "annot", "histor", "activit", "timeline")):
                        ch.setdefault(k, 0)
                        if v:
                            ch[k] += 1
            out["chaves_de_nota"] = ch; out["amostra_n"] = n
        except Exception as e:
            out["erro"] = repr(e)[:160]
    return out


# ======================= DIARIO EM IMAGEM (30/10) =======================
@app.get("/diario/imagem")
def rota_diario_imagem(dia: str = "", authorization: str = Header(default=""), x_idm_secret: str = Header(default="")):
    """Previa da imagem (base64) do diario de 'dia' (padrao: ontem). Nao envia nada. Master/segredo."""
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    import base64 as _b
    r = _diario.gerar(dia or None, gravar=False)
    if not r.get("ok"):
        return r
    return {"ok": True, "dia": r["dia"], "png_b64": _b.b64encode(_diario.imagem(r)).decode()}

@app.post("/diario/teste_imagem")
def rota_diario_teste_imagem(dia: str = "", authorization: str = Header(default=""), x_idm_secret: str = Header(default="")):
    """Envia so a IMAGEM do diario para o numero do Diario (teste pedido pelo Xandao em 30/10)."""
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    r = _diario.gerar(dia or None, gravar=False)
    if not r.get("ok"):
        return r
    return _diario.enviar_imagem(_diario.imagem(r), legenda="Diário comercial, teste da versão em imagem")


# ======================= AUDITORIA DE ETIQUETAS (30/10, so leitura) =======================
@app.get("/admin/etiquetas_auditoria")
def admin_etiquetas_auditoria(x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    """Cruza as etiquetas de cada contato da CliniChat com a ficha viva (tipo, identidade, servicos da conversa).
    So leitura: nao escreve nada no Clinic Expert."""
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    convs = _cruz._lista(None, cap=3000)
    db = _fw._get_db()
    fichas = {}
    for d in db.collection("escuta_leads").stream():
        x = d.to_dict() or {}
        ia = x.get("ia") or {}
        fichas[d.id] = {"tipo": x.get("tipo_contato"), "ident": x.get("identidade"), "serv": ia.get("servicos") or [],
                        "cir": ia.get("cirurgias_origem") or [], "orig": x.get("origem_codigo"), "sit": x.get("situacao_crm")}
    linhas, seen = [], set()
    for c in convs:
        ct = c.get("contact") or {}
        f = _cruz._fone(ct.get("phone") or c.get("identifier"))
        k = f or str(c.get("id"))
        if k in seen:
            continue
        seen.add(k)
        tags = [t.get("label") for t in (ct.get("tags") or []) if isinstance(t, dict)]
        fx = fichas.get(f) or {}
        linhas.append({"nome": ct.get("name"), "fone": f, "ext": ct.get("externalId"), "ctype": ct.get("type"),
                       "tags": tags, "tipo": fx.get("tipo"), "ident": fx.get("ident") or _cruz.classifica_identidade(f, ct.get("name")),
                       "serv": fx.get("serv"), "cir": fx.get("cir"), "orig": fx.get("orig"), "sit": fx.get("sit")})
    return {"ok": True, "contatos": len(linhas), "linhas": linhas}

@app.post("/admin/etiquetas_rodar")
def admin_etiquetas_rodar(aplicar: int = 0, x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    """aplicar=0: simulacao (lista o que seria etiquetado). aplicar=1: aplica (so adiciona; so leads)."""
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    import etiquetas as _etq
    return _etq.rodar(bool(aplicar), "manual")


# ======================= PASSO 4 (30/10): aviso do cracha + comparacao banco x CliniChat =======================
def _aviso_cracha_whatsapp():
    """9h05/13h05/18h05 (26/11): aviso do cracha no WhatsApp do Xandao.
    72h a 24h: 1 aviso por dia. 24h ou menos: URGENTE a cada rodada. Vencido: nao da para enviar pela
    CliniChat (canal morre junto) -> registra em escuta_alertas e o vigia externo (push + e-mail) cobra."""
    try:
        ti = _fw.token_info()
        hh = ti.get("expira_em_horas")
        db = _fw._get_db()
        agora = _sp_now()
        if ti.get("vencido") or ti.get("nivel") == "sem_cracha":
            db.collection("escuta_alertas").document("cracha_vencido_" + agora.date().isoformat()).set(
                {"registrado_em": agora.isoformat(timespec="seconds"), "nivel": ti.get("nivel"), "horas": hh}, merge=True)
            return
        if hh is None or hh > 72:
            return
        urgente = hh <= 24
        k = "cracha_" + agora.date().isoformat() + (("_%02dh" % agora.hour) if urgente else "")
        ref = db.collection("escuta_alertas").document(k)
        if ref.get().exists:
            return
        if urgente:
            txt = ("🚨 URGENTE Jarbas: o crachá da CliniChat vence em %d h. Quando vencer o IDM PARA: painel, Diário, "
                   "etiquetas e cadência das meninas. A renovação automática não conseguiu (provável Senha IDM vencida): renove a Senha IDM agora." % int(hh))
        else:
            txt = ("⚠️ Jarbas: o crachá da CliniChat vence em %d h e a renovação automática não conseguiu (provável Senha IDM vencida). "
                   "Renove a Senha IDM para o painel, o radar, as etiquetas e o Diário continuarem funcionando." % int(hh))
        r = _diario.enviar(txt)
        ref.set({"enviado_em": agora.isoformat(timespec="seconds"), "ok": r.get("ok"), "erro": r.get("erro"), "horas": hh})
    except Exception as e:
        print("[cracha] aviso erro:", repr(e)[:120], flush=True)

try:
    _coletor.NOVIDADE_HOOKS  # garante modulo carregado
except Exception:
    pass

def _vigia_senha_idm():
    """01/12: a Senha IDM (app_jwt) foi recusada por ~20h sem aviso no WhatsApp (so o crachá tinha aviso).
    A cada 10 min (06h-23h59) testa a API interna do CE. 2 falhas seguidas = WhatsApp do Xandao na hora,
    repete a cada 3 h enquanto seguir quebrada; quando voltar, avisa que voltou."""
    agora = _sp_now()
    if agora.hour < 6:
        return
    try:
        db = _fw._get_db()
        ref = db.collection("escuta_alertas").document("senha_idm")
        st = ref.get().to_dict() or {}
        _, err = _cruz._api_interna_all("api/crm/opportunity?per_page=1", cap_pages=1)
        iso = agora.isoformat(timespec="seconds")
        if not err:
            if st.get("avisado_em"):
                _diario.enviar("✅ Jarbas: a Senha IDM voltou a funcionar. Abertura de oportunidade, donos, CRM e vendas do painel voltaram a ler ao vivo.")
            ref.set({"falhas": 0, "ok_em": iso, "erro": None, "avisado_em": None, "desde": None})
            return
        falhas = int(st.get("falhas") or 0) + 1
        desde = st.get("desde") or iso
        upd = {"falhas": falhas, "erro": err, "desde": desde, "ultima_falha": iso}
        ult = st.get("avisado_em")
        repetir = True
        if ult:
            try:
                repetir = (agora - dt.datetime.fromisoformat(ult)).total_seconds() >= 3 * 3600
            except Exception:
                repetir = True
        if falhas >= 2 and repetir:
            txt = ("🚨 Jarbas: o Clinic Expert está recusando a Senha IDM (%s) desde %s. PARADO: abertura automática de oportunidade, "
                   "troca de dono, leitura do CRM e de vendas (o painel mostra CONGELADO). "
                   "Ação: no notebook, abra o navegador do app Claude (Ctrl+Shift+B), entre no Clinic Expert com o usuário Jarbas IDM "
                   "e peça ao Jarbas para renovar a Senha IDM. Sem notebook: Atalho Renovar IDM no iPhone, perfil Jarbas do Safari."
                   % (err, desde.replace("T", " ")[:16]))
            r = _diario.enviar(txt)
            upd["avisado_em"] = iso
            upd["aviso_ok"] = r.get("ok")
        ref.set(upd, merge=True)
    except Exception as e:
        print("[senha_idm] vigia erro:", repr(e)[:120], flush=True)

@app.get("/senha_idm_status")
def senha_idm_status():
    try:
        return _fw._get_db().collection("escuta_alertas").document("senha_idm").get().to_dict() or {}
    except Exception as e:
        return {"erro": repr(e)[:120]}

@app.on_event("startup")
def _passo4_start():
    try:
        if _coletor._SCHED is not None:
            _coletor._SCHED.add_job(_vigia_senha_idm, "interval", minutes=10)
            _coletor._SCHED.add_job(_aviso_cracha_whatsapp, "cron", hour="9,13,18", minute=5)
    except Exception as e:
        print("[passo4] start erro:", e, flush=True)

@app.get("/admin/fonte_comparar")
def admin_fonte_comparar(amostra: int = 12, x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    """Prova do passo 4: compara o BANCO com a CliniChat (lista de conversas, ultima msg e transcricao)."""
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    import fonte as _fonte, jarbas as _jb
    out = {"fonte_st": _fonte.ST}
    idx = _fonte.indice(max_idade_min=10**6, forcar=True) or []
    vivo = _cruz._lista(None, cap=3000)
    a = {str(c.get("conversationId")): c for c in idx}
    b = {str(c.get("conversationId")): c for c in vivo}
    so_banco = [k for k in a if k not in b]
    so_vivo = [k for k in b if k not in a]
    lt_dif = [k for k in a if k in b and (_cruz._lt_conv(a[k]) or "")[:16] != (_cruz._lt_conv(b[k]) or "")[:16]]
    de_dif = [k for k in a if k in b and _cruz._de_conv(a[k]) != _cruz._de_conv(b[k])]
    tg_dif = [k for k in a if k in b and sorted(t.get("uuid") for t in ((a[k].get("contact") or {}).get("tags") or []))
              != sorted(t.get("uuid") for t in ((b[k].get("contact") or {}).get("tags") or []) if isinstance(t, dict))]
    out["lista"] = {"banco": len(a), "clinichat": len(b), "so_no_banco": len(so_banco), "so_na_clinichat": len(so_vivo),
                    "data_ultima_msg_diferente": len(lt_dif), "quem_mandou_diferente": len(de_dif), "etiquetas_diferentes": len(tg_dif),
                    "exemplos_so_clinichat": [(b[k].get("contact") or {}).get("name") for k in so_vivo[:5]]}
    # transcricao e ultima msg: amostra das conversas mais recentes
    rec = sorted(b.values(), key=lambda c: _cruz._lt_conv(c) or "", reverse=True)[:amostra]
    tr_ok = tr_parcial = tr_sem = 0
    ul_ok = ul_dif = ul_sem = 0
    det = []
    for c in rec:
        cid = str(c.get("conversationId"))
        db_t = _fonte.transcript(cid, 25, forcar=True)
        data, err = _cruz._cc("/conversation/messages/%s?from=0&to=25&orderBy=createdAt%%3ADESC&filters=%%7B%%7D" % cid)
        its = sorted([m for m in ((data or {}).get("conversationItems") or []) if m.get("senderType") in ("contacts", "users")],
                     key=lambda m: m.get("date") or "")
        vivo_txt = [(m.get("content") or "").strip() for m in its if (m.get("content") or "").strip()]
        if not db_t:
            tr_sem += 1
        else:
            banco_txt = [l.split(": ", 1)[1] for l in db_t[0]]
            ult = vivo_txt[-5:]
            hit = sum(1 for t in ult if t in banco_txt)
            if hit == len(ult):
                tr_ok += 1
            else:
                tr_parcial += 1
                det.append({"nome": (c.get("contact") or {}).get("name"), "ultimas_vivo": len(ult), "achadas_no_banco": hit})
        m = _fonte.ultima(cid, _cruz._lt_conv(c), forcar=True)
        if not m:
            ul_sem += 1
        elif its and m.get("de") == ("lead" if its[-1].get("senderType") == "contacts" else "equipe"):
            ul_ok += 1
        else:
            ul_dif += 1
    out["transcricao"] = {"amostra": len(rec), "igual": tr_ok, "parcial": tr_parcial, "sem_no_banco": tr_sem, "detalhe": det[:6]}
    out["ultima_msg"] = {"igual": ul_ok, "diferente": ul_dif, "sem_no_banco_ou_atrasado": ul_sem}
    return out

@app.post("/admin/releitura")
def admin_releitura(x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    """Rele (em segundo plano) as conversas cuja ultima msg e do lead, para gravar as reacoes."""
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    threading.Thread(target=lambda: print("[releitura]", _coletor.releitura(), flush=True), daemon=True).start()
    return {"ok": True, "iniciado": True}

@app.post("/admin/fonte_modo")
def admin_fonte_modo(lista: str = "", conversa: str = "", x_idm_secret: str = Header(default=""), authorization: str = Header(default="")):
    """Vira a chave por frente: firestore | clinichat (sem publicar de novo)."""
    if not _admin_ok(x_idm_secret, authorization):
        raise HTTPException(status_code=401, detail="unauthorized")
    for v in (lista, conversa):
        if v and v not in ("firestore", "clinichat"):
            raise HTTPException(status_code=400, detail="use firestore ou clinichat")
    import fonte as _fonte
    return _fonte.definir_modo(lista or None, conversa or None)


# ======================= FECHAMENTOS MENSAIS (relatório de origem/tráfego congelado) =======================
# 02/11/2026. ADITIVO. O fechamento do mês fica CONGELADO no Firestore (coleção relatorios_mensais),
# nunca no repositório (o repo é público e o relatório tem nome de cliente).
# Versão "gestao" = completa (master/gestao). Versão "marketing" = sem erros do comercial, sem telefone (comercial+gestao).
# A aba Marketing do IDM mostra a lista; depois vira também o painel vivo (passo B).
import re
_REL_COLL = "relatorios_mensais"

def _rel_pode(perfil, versao):
    g = perfil.get("master") is True or perfil.get("role") == "gestao"
    return g if versao == "gestao" else True

@app.get("/app/marketing", response_class=HTMLResponse)
def app_marketing():
    import os as _os
    with open(_os.path.join(_os.path.dirname(__file__), "marketing.html"), encoding="utf-8") as _f:
        html_ = _f.read()
    inj = '<script>window.IDM_APP=1;window.IDM_ORIGIN=%s;</script>' % json.dumps(IDM_ORIGIN)
    html_ = html_.replace("<head>", "<head>" + inj, 1)
    return HTMLResponse(html_, headers={"Content-Security-Policy": "frame-ancestors " + IDM_ORIGIN, "Cache-Control": "no-store"})

@app.get("/api/relatorios")
def api_relatorios(authorization: str = Header(default="")):
    _uid, _p = _usuario_mkt(authorization)
    db = _fw._get_db()
    itens = []
    for d in db.collection(_REL_COLL).stream():
        x = d.to_dict() or {}
        if _rel_pode(_p, x.get("versao")):
            itens.append({"id": d.id, "titulo": x.get("titulo") or d.id, "mes": x.get("mes"), "versao": x.get("versao"), "criado_em": x.get("criado_em")})
    itens.sort(key=lambda i: (i.get("mes") or "", 0 if i.get("versao") == "gestao" else 1), reverse=False)
    itens.sort(key=lambda i: i.get("mes") or "", reverse=True)
    return {"ok": True, "itens": itens}

@app.get("/api/relatorios/{doc_id}")
def api_relatorio(doc_id: str, authorization: str = Header(default="")):
    _uid, _p = _usuario_mkt(authorization)
    d = _fw._get_db().collection(_REL_COLL).document(doc_id).get()
    if not d.exists:
        raise HTTPException(status_code=404, detail="nao encontrado")
    x = d.to_dict() or {}
    if not _rel_pode(_p, x.get("versao")):
        raise HTTPException(status_code=403, detail="so gestao")
    return {"ok": True, "html": x.get("html", ""), "criado_em": x.get("criado_em"), "titulo": x.get("titulo")}

@app.post("/api/relatorios/upload")
async def api_relatorio_upload(request: Request, authorization: str = Header(default="")):
    _uid, _p = _usuario_leads(authorization)
    if _p.get("master") is not True:
        raise HTTPException(status_code=403, detail="so master publica fechamento")
    b = await request.json()
    mes, versao, html_ = str(b.get("mes", "")), str(b.get("versao", "")), b.get("html") or ""
    if not re.match(r"^\d{4}-\d{2}$", mes) or versao not in ("gestao", "marketing") or len(html_) < 1000:
        raise HTTPException(status_code=400, detail="mes AAAA-MM, versao gestao|marketing, html")
    if len(html_.encode("utf-8")) > 900_000:
        raise HTTPException(status_code=413, detail="html grande demais para 1 doc")
    import datetime as _d
    doc_id = "%s_%s" % (mes, versao)
    _fw._get_db().collection(_REL_COLL).document(doc_id).set({
        "mes": mes, "versao": versao, "titulo": b.get("titulo") or doc_id, "html": html_,
        "criado_em": _d.datetime.utcnow().isoformat() + "Z", "criado_por": _uid})
    return {"ok": True, "id": doc_id, "bytes": len(html_)}

@app.post("/api/relatorios/importar")
async def api_relatorio_importar(request: Request, authorization: str = Header(default="")):
    # Importa um fechamento que veio CIFRADO no repositório (repo público): só master, com a chave.
    _uid, _p = _usuario_leads(authorization)
    if _p.get("master") is not True:
        raise HTTPException(status_code=403, detail="so master publica fechamento")
    import gzip as _gz, hashlib as _hl, os as _os, datetime as _d
    b = await request.json()
    mes, versao, chave = str(b.get("mes", "")), str(b.get("versao", "")), str(b.get("chave", "")).encode()
    if not re.match(r"^\d{4}-\d{2}$", mes) or versao not in ("gestao", "marketing"):
        raise HTTPException(status_code=400, detail="mes/versao")
    p = _os.path.join(_os.path.dirname(__file__), "relatorios_cifrados", "%s_%s.bin" % (mes, versao))
    if not _os.path.exists(p):
        raise HTTPException(status_code=404, detail="arquivo cifrado nao encontrado")
    raw = open(p, "rb").read(); h, c = raw[:32], raw[32:]
    ks = bytearray(); i = 0
    while len(ks) < len(c):
        ks += _hl.sha256(chave + i.to_bytes(8, "big")).digest(); i += 1
    try:
        html_b = _gz.decompress(bytes(x ^ y for x, y in zip(c, ks)))
    except Exception:
        raise HTTPException(status_code=400, detail="chave errada")
    if _hl.sha256(html_b).digest() != h:
        raise HTTPException(status_code=400, detail="conferencia falhou")
    doc_id = "%s_%s" % (mes, versao)
    _fw._get_db().collection(_REL_COLL).document(doc_id).set({
        "mes": mes, "versao": versao, "titulo": b.get("titulo") or doc_id, "html": html_b.decode("utf-8"),
        "criado_em": _d.datetime.utcnow().isoformat() + "Z", "criado_por": _uid})
    return {"ok": True, "id": doc_id, "bytes": len(html_b)}


# ============================================================
# FICHA DE SESSOES — catalogo e pacientes vivos do Clinic Expert
# ============================================================
# Por que existe: ate 04/11/2026 a ficha (public/ficha.html) carregava a
# lista de servicos de um array ESCRITO DENTRO DO HTML, congelado na
# extracao de 14/09/2026. Servico cadastrado no CE depois disso nunca
# aparecia, e so dava para registrar pela opcao "Outro".
#
# A ponte com o CE ja existe aqui (app_jwt renovado pelo favorito
# "Renovar IDM"), entao a ficha passa a perguntar ao backend em vez de
# carregar lista morta. Quem chama precisa ser usuario autenticado do
# app — mesma checagem do /jarbas/analise.
#
# Cache: 10 minutos. Nao e "horas", e evita 4 chamadas ao CE a cada
# abertura da ficha. Quem acabou de cadastrar um servico usa ?forcar=1
# (botao "atualizar lista" na ficha) e ve na hora.

_FICHA_CACHE = {"em": 0.0, "dados": None}
_FICHA_TTL = 600  # segundos

def _ficha_auth(authorization: str, x_idm_secret: str) -> bool:
    return _jarbas_auth(authorization, x_idm_secret)

def _ce_pagina(path):
    """Uma pagina da API interna do CE, sem paginar tudo."""
    tok = _cruz._app_jwt()
    if not tok:
        return None, "sem_app_jwt"
    import urllib.request as _ur, urllib.error as _ue, json as _js
    url = _cruz.INTERNAL + "/" + path.lstrip("/")
    req = _ur.Request(url, headers={"Authorization": "Bearer " + tok,
                                    "User-Agent": _cruz.mf.UA, "Accept": "application/json"})
    try:
        with _ur.urlopen(req, timeout=30) as r:
            return _js.loads(r.read().decode("utf-8", "ignore")), None
    except _ue.HTTPError as e:
        return None, "http_%s" % e.code
    except Exception as e:
        return None, str(e)[:60]

def _monta_catalogo():
    # Servicos: no CE chamam-se consultation-type. O sufixo /search e obrigatorio
    # (sem ele o endpoint devolve 405).
    servicos, e1 = _cruz._api_interna_all("api/consultation-types/search?per_page=100")
    pacotes,  e2 = _cruz._api_interna_all("api/combos/search?per_page=100")

    def _cat(s):
        c = s.get("consultation_type_category")
        if isinstance(c, dict):
            return c.get("description") or c.get("name") or "Sem categoria no Clinic Expert"
        return "Sem categoria no Clinic Expert"

    lista_s = [{"n": (s.get("description") or "").strip(), "c": _cat(s)}
               for s in (servicos or []) if s.get("active", True) and (s.get("description") or "").strip()]
    lista_p = [{"n": (p.get("name") or "").strip()}
               for p in (pacotes or []) if (p.get("name") or "").strip()]

    # ordem estavel: categoria, depois nome
    lista_s.sort(key=lambda x: (x["c"], x["n"].lower()))
    lista_p.sort(key=lambda x: x["n"].lower())

    return {
        "ok": not (e1 and e2),
        "erro": e1 or e2,
        "gerado_em": dt.datetime.utcnow().isoformat() + "Z",
        "servicos": lista_s,
        "pacotes": lista_p,
        "total": {"servicos": len(lista_s), "pacotes": len(lista_p)},
    }

# Persistencia do ultimo catalogo bom. O Render do plano free reinicia
# sozinho e derruba o cache de memoria; e o cracha do CE pode vencer.
# Nos dois casos a ficha nao pode cair para a lista de 14/09 — tem de
# receber a ULTIMA lista boa conhecida, marcada como tal.
_FICHA_DOC = ("ficha_catalogo", "atual")

def _catalogo_guardar(d):
    try:
        _fw._get_db().collection(_FICHA_DOC[0]).document(_FICHA_DOC[1]).set({
            "servicos": d["servicos"], "pacotes": d["pacotes"],
            "total": d["total"], "gerado_em": d["gerado_em"]})
    except Exception:
        pass

def _catalogo_ultimo_bom():
    try:
        snap = _fw._get_db().collection(_FICHA_DOC[0]).document(_FICHA_DOC[1]).get()
        if not snap.exists:
            return None
        d = snap.to_dict() or {}
        if not d.get("servicos"):
            return None
        d["ok"] = True
        d["origem"] = "ultimo_bom"
        return d
    except Exception:
        return None

@app.get("/api/ficha/catalogo")
def ficha_catalogo(forcar: int = 0,
                   authorization: str = Header(default=""),
                   x_idm_secret: str = Header(default="")):
    if not _ficha_auth(authorization, x_idm_secret):
        raise HTTPException(status_code=401, detail="unauthorized")
    import time as _t
    agora = _t.time()
    if not forcar and _FICHA_CACHE["dados"] and (agora - _FICHA_CACHE["em"]) < _FICHA_TTL:
        d = dict(_FICHA_CACHE["dados"]); d["do_cache"] = True; d.setdefault("origem","clinic_expert")
        d["idade_seg"] = int(agora - _FICHA_CACHE["em"])
        return d
    d = _monta_catalogo()
    if d.get("servicos"):
        d["origem"] = "clinic_expert"
        _FICHA_CACHE["dados"] = d
        _FICHA_CACHE["em"] = agora
        _catalogo_guardar(d)         # guarda a ultima lista boa
        d["do_cache"] = False
        d["idade_seg"] = 0
        return d

    # CE nao respondeu: devolve a ultima lista boa em vez de nada
    ub = _catalogo_ultimo_bom()
    if ub:
        ub["do_cache"] = True
        ub["idade_seg"] = None
        ub["erro"] = d.get("erro")
        return ub
    d["origem"] = "falhou"
    d["do_cache"] = False
    d["idade_seg"] = 0
    return d

@app.get("/api/ficha/pacientes")
def ficha_pacientes(q: str = "",
                    authorization: str = Header(default=""),
                    x_idm_secret: str = Header(default="")):
    """Busca paciente por nome ou telefone. So devolve nome, telefone e o
    codigo no CE — nada de financeiro, prontuario ou agenda."""
    if not _ficha_auth(authorization, x_idm_secret):
        raise HTTPException(status_code=401, detail="unauthorized")
    termo = (q or "").strip()
    if len(termo) < 3:
        return {"pacientes": []}
    # 'term' e o unico parametro que filtra de verdade nesse endpoint:
    # search, q, name, query, nome e filter[name] devolvem a lista inteira.
    import urllib.parse as _up
    d, err = _ce_pagina("api/person?per_page=25&term=" + _up.quote(termo))
    if err:
        raise HTTPException(status_code=502, detail="clinic_expert: %s" % err)
    linhas = d if isinstance(d, list) else (d.get("data") or [])
    out = []
    for p in linhas:
        if p.get("is_patient") is False:
            continue
        nome = (p.get("name") or "").strip()
        if not nome:
            continue
        out.append({"ceId": p.get("id"),
                    "nome": nome,
                    "telefone": (p.get("formatted_phone") or p.get("phone") or "")})
    return {"pacientes": out[:15]}


# ======================= PAINEL VIVO DO MARKETING (06/11/2026) =======================
@app.get("/api/marketing/vivo")
def api_mkt_vivo(de: str, ate: str, debug: str = "", atualizar: int = 0, authorization: str = Header(default="")):
    _uid, _p = _usuario_mkt(authorization)
    if not (re.match(r"^\d{4}-\d{2}-\d{2}$", de) and re.match(r"^\d{4}-\d{2}-\d{2}$", ate)) or de > ate:
        raise HTTPException(status_code=400, detail="de/ate AAAA-MM-DD")
    import painel_mkt as _pm
    if debug and _eh_gestao(_p):
        return _pm.debug(debug, de, ate)
    import copy as _copy
    _pm.iniciar_laco()
    r = _copy.deepcopy(_pm.pronto(de, ate, forcar=bool(atualizar) and _p.get("master") is True))
    g = _eh_gestao(_p)
    r["eu"] = {"gestao": g, "role": _p.get("role"), "master": _p.get("master") is True}
    if not g:   # versao do marketing: sem telefone e sem os erros internos do comercial
        for x in r["leads"]:
            x["fone_id"] = hmac.new(b"mkt", (x.pop("fone", "") or "").encode(), "sha1").hexdigest()[:10]
            x.pop("furos", None); x.pop("dono", None)
        from collections import Counter as _C
        r["fora"] = [{"nome": "", "motivo": m, "n": n} for m, n in _C(f["motivo"].split(" (")[0] for f in r.get("fora", [])).most_common()]
    else:
        for x in r["leads"]:
            x["fone_id"] = x.get("fone")
    return r

@app.post("/api/admin/conta-marketing")
async def api_admin_conta_mkt(request: Request, authorization: str = Header(default="")):
    """Master cria (ou reaproveita) conta com role marketing e devolve link para a pessoa definir a senha."""
    _uid, _p = _usuario_mkt(authorization)
    if not (_eh_gestao(_p) and _p.get("master") is True):
        raise HTTPException(status_code=403, detail="so master")
    b = await request.json()
    email = str(b.get("email") or "").strip().lower(); nome = str(b.get("nome") or "").strip()[:60]
    if not re.match(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", email) or not nome:
        raise HTTPException(status_code=400, detail="email/nome")
    import firebase_writer as _fwm
    db = _fwm._get_db()
    from firebase_admin import auth as _fa
    try:
        u = _fa.get_user_by_email(email); novo = False
    except _fa.UserNotFoundError:
        u = _fa.create_user(email=email, display_name=nome); novo = True
    ref = db.collection("users").document(u.uid)
    s = ref.get()
    if s.exists and (s.to_dict() or {}).get("role") not in (None, "", "marketing"):
        raise HTTPException(status_code=409, detail="conta ja existe com outro perfil")
    ref.set({"email": email, "name": nome, "role": "marketing"}, merge=True)
    return {"ok": True, "uid": u.uid, "novo": novo, "link_senha": _fa.generate_password_reset_link(email)}

@app.post("/api/marketing/recarga")
def api_mkt_recarga(dias: int = 40, authorization: str = Header(default="")):
    """Recarga retroativa das conversas (gestao master). Idempotente por id de mensagem."""
    _uid, _p = _usuario_mkt(authorization)
    if not (_eh_gestao(_p) and _p.get("master") is True):
        raise HTTPException(status_code=403, detail="so master")
    import threading as _th
    dias = max(1, min(int(dias), 120))
    if not _coletor._LOCKS["backfill"].acquire(blocking=False):
        return {"ok": False, "motivo": "recarga ja rodando", "progresso": _coletor.BACKFILL}
    _th.Thread(target=_coletor._backfill_run, args=(dias,), daemon=True).start()
    return {"ok": True, "dias": dias}

@app.post("/api/marketing/origem")
async def api_mkt_origem(request: Request, authorization: str = Header(default="")):
    _uid, _p = _usuario_mkt(authorization)
    if not _eh_gestao(_p):
        raise HTTPException(status_code=403, detail="so gestao corrige origem")
    b = await request.json()
    fo = str(b.get("fone") or "")
    if not re.match(r"^\d{10}$", fo):
        raise HTTPException(status_code=400, detail="fone")
    import datetime as _d
    ref = _fw._get_db().collection("mkt_origem_override").document(fo)
    if b.get("apagar"):
        ref.delete(); return {"ok": True, "apagado": fo}
    doc = {"bucket": b.get("bucket") if b.get("bucket") in ("trafego", "reativacao", "mkt", "rel", "nao") else None,
           "canal": b.get("canal") or None, "nao_lead": bool(b.get("nao_lead")),
           "prova": (b.get("prova") or "informada pela gestão")[:200], "por": _p.get("name") or _uid,
           "em": _d.datetime.utcnow().isoformat() + "Z"}
    ref.set(doc)
    return {"ok": True, "fone": fo, **doc}

_NOTA_TIPOS = ("acao", "problema", "bloqueio", "criativo", "orcamento", "outro")

@app.get("/api/marketing/notas")
def api_mkt_notas(de: str, ate: str, authorization: str = Header(default="")):
    _uid, _p = _usuario_mkt(authorization)
    out = []
    for d in _fw._get_db().collection("mkt_notas").stream():
        n = d.to_dict() or {}
        if de <= (n.get("data") or "") <= ate:
            n["id"] = d.id; n["meu"] = n.get("uid") == _uid
            hoje = (dt.datetime.utcnow() - dt.timedelta(hours=3)).date().isoformat()
            n["editavel"] = n["meu"] and (n.get("criado_em") or "")[:10] == hoje
            n.pop("uid", None); out.append(n)
    out.sort(key=lambda n: (n.get("data") or "", n.get("criado_em") or ""))
    return {"ok": True, "notas": out}

@app.post("/api/marketing/notas")
async def api_mkt_nota_grava(request: Request, authorization: str = Header(default="")):
    _uid, _p = _usuario_mkt(authorization)
    if not (_eh_gestao(_p) or _p.get("role") == "marketing"):
        raise HTTPException(status_code=403, detail="so marketing e gestao anotam")
    b = await request.json()
    db = _fw._get_db(); col = db.collection("mkt_notas")
    hoje = (dt.datetime.utcnow() - dt.timedelta(hours=3)).date().isoformat()
    if b.get("id"):
        ref = col.document(str(b["id"])); cur = ref.get()
        if not cur.exists: raise HTTPException(status_code=404, detail="nota")
        c = cur.to_dict() or {}
        if c.get("uid") != _uid or (c.get("criado_em") or "")[:10] != hoje:
            raise HTTPException(status_code=403, detail="so o autor, no mesmo dia")
        if b.get("apagar"):
            ref.delete(); return {"ok": True}
    else:
        ref = col.document()
    data = str(b.get("data") or hoje)[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", data): raise HTTPException(status_code=400, detail="data")
    txt = str(b.get("texto") or "").strip()[:1000]
    if not txt: raise HTTPException(status_code=400, detail="texto")
    doc = {"data": data, "tipo": b.get("tipo") if b.get("tipo") in _NOTA_TIPOS else "outro", "campanha": str(b.get("campanha") or "")[:30],
           "texto": txt, "autor": _p.get("name") or "?", "uid": _uid, "lado": "marketing" if _p.get("role") == "marketing" else "gestao"}
    if not b.get("id"):
        doc["criado_em"] = (dt.datetime.utcnow() - dt.timedelta(hours=3)).isoformat()[:16]
    ref.set(doc, merge=True)
    return {"ok": True, "id": ref.id}

# ======================= PASSO 5: DIAGNOSTICO DO ATENDIMENTO (30/11) =======================
# So leitura do banco; grava em escuta_diagnostico. Disparo por escuta_diagnostico_ctl/pedido (status=pendente).
import diagnostico_atendimento as _diag_at
_diag_at._admin_ok = _admin_ok
app.include_router(_diag_at.router)
