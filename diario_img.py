# -*- coding: utf-8 -*-
"""
IDM - Diario em IMAGEM (30/10/2026). Desenha um PNG 1080px de largura a partir de `dados` do diario.gerar().
Pillow puro (sem navegador). Fontes Inter (OFL) na pasta fonts/. Sem emoji (a fonte nao tem): icones = formas.
"""
import os, io

from PIL import Image, ImageDraw, ImageFont

_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
_F = {}

def _font(peso, tam):
    k = (peso, tam)
    if k not in _F:
        arq = {"r": "Inter-Regular.otf", "s": "Inter-SemiBold.otf", "b": "Inter-ExtraBold.otf"}[peso]
        _F[k] = ImageFont.truetype(os.path.join(_DIR, arq), tam)
    return _F[k]

BG = (238, 241, 238); CARD = (255, 255, 255); FG = (23, 32, 28); MUT = (94, 107, 100); LINE = (230, 235, 231)
BRAND = (15, 91, 78); OK = (46, 139, 87); MID = (184, 134, 28); BAD = (198, 71, 44); BLUE = (47, 111, 159)
SOFT = {"bad": (253, 232, 226), "mid": (251, 241, 220), "blue": (228, 238, 246), "ok": (227, 242, 234), "bar": (238, 242, 239)}
DIAS = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
W, PAD = 1080, 36


def _num(v, casas=1):
    if v is None:
        return "—"
    s = ("%." + str(casas) + "f") % float(v)
    return s.replace(".", ",")

def _brl(v):
    return "R$ " + ("{:,.0f}".format(v or 0)).replace(",", ".")

def _cor_nota(n):
    return OK if n >= 4.5 else (MID if n >= 3 else BAD)

def _wrap(d, txt, fonte, larg):
    linhas, cur = [], ""
    for w in str(txt or "").split():
        t = (cur + " " + w).strip()
        if d.textlength(t, font=fonte) <= larg:
            cur = t
        else:
            if cur:
                linhas.append(cur)
            cur = w
    if cur:
        linhas.append(cur)
    return linhas or [""]


def corta_global(d, t, larg):
    f = _font("r", 19)
    t = str(t or "")
    while t and d.textlength(t, font=f) > larg:
        t = t[:-1]
    return t


def render(dados, dia_iso, gerado_txt=""):
    import datetime as _dt
    dd = _dt.date.fromisoformat(dia_iso)
    img = Image.new("RGB", (W, 4000), BG)
    d = ImageDraw.Draw(img)
    y = PAD

    def card(y0, h, borda=None):
        d.rounded_rectangle([PAD, y0, W - PAD, y0 + h], radius=22, fill=CARD)
        if borda:
            d.rounded_rectangle([PAD, y0, PAD + 10, y0 + h], radius=5, fill=borda)

    # cabecalho
    d.rounded_rectangle([PAD, y, W - PAD, y + 190], radius=28, fill=BRAND)
    d.text((PAD + 40, y + 32), "IDM  ·  DIÁRIO COMERCIAL", font=_font("s", 22), fill=(190, 214, 207))
    d.text((PAD + 40, y + 66), "%s, %s" % (DIAS[dd.weekday()], dd.strftime("%d/%m")), font=_font("b", 54), fill=(255, 255, 255))
    d.text((PAD + 40, y + 140), gerado_txt or "dados do banco do IDM", font=_font("r", 21), fill=(190, 214, 207))
    y += 190 + 18

    # KPIs
    kw = (W - 2 * PAD - 3 * 16) // 4
    t1 = dados.get("t1_mediana_min")
    kpis = [("Leads novos", str(dados.get("leads_novos", 0)), FG, "%d conversas · %d cliente(s)" % (dados.get("chegadas", 0), dados.get("clientes_voltaram", 0))),
            ("Custo por lead", _brl(dados.get("cpl")) if dados.get("cpl") else "—", FG,
             "Meta: R$ %s · %d conv." % (_num(dados.get("meta_gasto"), 2), dados.get("meta_conversas", 0))),
            ("1ª resposta", ("%d min" % int(t1)) if t1 is not None else "—", OK if (t1 or 99) <= 15 else (MID if (t1 or 99) <= 60 else BAD),
             "mediana · %d acima de 1h" % dados.get("t1_acima_1h", 0)),
            ("Vendas", str(dados.get("vendas", 0)), OK if dados.get("vendas") else BAD, "%d orçamento(s)" % dados.get("orcamentos", 0))]
    for i, (lab, val, cor, sub) in enumerate(kpis):
        x = PAD + i * (kw + 16)
        d.rounded_rectangle([x, y, x + kw, y + 170], radius=22, fill=CARD)
        d.text((x + 22, y + 22), lab, font=_font("s", 21), fill=MUT)
        fv = _font("b", 50 if d.textlength(val, font=_font("b", 50)) < kw - 40 else 38)
        d.text((x + 22, y + 56), val, font=fv, fill=cor)
        for j, ln in enumerate(_wrap(d, sub, _font("r", 18), kw - 40)[:2]):
            d.text((x + 22, y + 118 + j * 22), ln, font=_font("r", 18), fill=MUT)
    y += 170 + 18

    # atencao agora (dado errado / risco de perder o lead)
    at = dados.get("atencao") or []
    if at:
        linhas = []
        for a in at[:6]:
            linhas += _wrap(d, "%s: %s" % ((a.get("nome") or "?").strip(), a.get("problema") or ""), _font("r", 22), W - 2 * PAD - 80)[:2]
        h = 80 + 30 * len(linhas) + 10
        d.rounded_rectangle([PAD, y, W - PAD, y + h], radius=22, fill=SOFT["bad"])
        d.text((PAD + 30, y + 24), "Atenção agora (%d)" % len(at), font=_font("b", 27), fill=BAD)
        for j, ln in enumerate(linhas):
            d.text((PAD + 30, y + 72 + j * 30), ln, font=_font("r", 22), fill=FG)
        y += h + 18

    # origem dos leads
    po = dados.get("por_origem") or {}
    if po:
        itens_o = sorted(po.items(), key=lambda x: -x[1])
        camp = sorted((dados.get("por_campanha") or {}).items(), key=lambda x: -x[1])
        extra = []
        if dados.get("meta_conversas") is not None and dados.get("meta_gasto"):
            extra.append("Meta contou %d conversas · chegaram pelo anúncio: %d · sem marca do anúncio: %d" % (
                dados.get("meta_conversas", 0), dados.get("trafego_pago_1a_msg", 0),
                max(dados.get("meta_conversas", 0) - dados.get("trafego_pago_1a_msg", 0), 0)))
        if dados.get("nao_informada"):
            extra.append("Origem não informada: %d · a equipe perguntou em %d" % (dados["nao_informada"], dados.get("nao_informada_perguntou", 0)))
        linhas_c = []
        for k, v in camp[:4]:
            linhas_c += ["%s: %d" % (k, v)]
        h = 80 + 46 * len(itens_o) + (34 + 28 * len(linhas_c) if linhas_c else 0) + 30 * sum(len(_wrap(d, e, _font("r", 20), W - 2 * PAD - 60)) for e in extra) + 16
        card(y, h)
        d.text((PAD + 30, y + 24), "Origem dos leads de ontem", font=_font("b", 27), fill=FG)
        yy = y + 76
        mx = max(v for _, v in itens_o) or 1
        for k, v in itens_o:
            lab = str(k) if len(str(k)) <= 30 else str(k)[:29] + "…"
            d.text((PAD + 30, yy), lab, font=_font("s", 21), fill=FG)
            bx0, bx1 = PAD + 420, W - PAD - 90
            d.rounded_rectangle([bx0, yy + 4, bx1, yy + 28], radius=12, fill=SOFT["bar"])
            cor = BRAND if str(k).startswith("Tráfego") else (MID if "não informada" in str(k) else OK)
            d.rounded_rectangle([bx0, yy + 4, bx0 + max(24, int((bx1 - bx0) * v / mx)), yy + 28], radius=12, fill=cor)
            d.text((W - PAD - 30 - d.textlength(str(v), font=_font("b", 26)), yy - 2), str(v), font=_font("b", 26), fill=FG)
            yy += 46
        if linhas_c:
            d.text((PAD + 30, yy + 4), "Tráfego pago por campanha", font=_font("s", 20), fill=MUT)
            yy += 34
            for ln in linhas_c:
                d.text((PAD + 46, yy), "• " + ln, font=_font("r", 20), fill=FG)
                yy += 28
        for e in extra:
            for ln in _wrap(d, e, _font("r", 20), W - 2 * PAD - 60):
                d.text((PAD + 30, yy + 4), ln, font=_font("r", 20), fill=MUT)
                yy += 30
        y += h + 18

    # lista dos leads de ontem
    ll = dados.get("leads_lista") or []
    if ll:
        h = 120 + 40 * len(ll[:8]) + (30 if len(ll) > 8 else 0)
        card(y, h)
        d.text((PAD + 30, y + 24), "Leads de ontem", font=_font("b", 27), fill=FG)
        cols = [PAD + 30, PAD + 300, PAD + 560, PAD + 820]
        for cx, t in zip(cols, ["Lead", "Origem", "Campanha", "Etapa CRM"]):
            d.text((cx, y + 72), t, font=_font("s", 18), fill=MUT)
        yy = y + 104
        def corta(t, larg, f):
            t = str(t or "")
            while t and d.textlength(t, font=f) > larg:
                t = t[:-1]
            return t
        for l in ll[:8]:
            f = _font("r", 20)
            d.line([PAD + 30, yy - 6, W - PAD - 30, yy - 6], fill=LINE, width=1)
            d.text((cols[0], yy), corta(l.get("nome"), 255, _font("s", 20)), font=_font("s", 20), fill=FG)
            d.text((cols[1], yy), corta(l.get("origem"), 245, f), font=f, fill=FG)
            d.text((cols[2], yy), corta(l.get("campanha") or "", 245, f), font=f, fill=MUT)
            et = l.get("etapa") or "?"
            d.text((cols[3], yy), corta(et, 190, f), font=f, fill=BAD if et == "sem oportunidade" else FG)
            yy += 40
        if len(ll) > 8:
            d.text((PAD + 30, yy), "+%d no Painel de Leads" % (len(ll) - 8), font=_font("r", 19), fill=MUT)
        y += h + 18

    # dinheiro
    h = 150
    card(y, h)
    d.text((PAD + 30, y + 24), "Orçamentos e vendas de ontem", font=_font("b", 27), fill=FG)
    def _rs(c):
        return "R$ " + ("{:,.0f}".format((c or 0) / 100.0)).replace(",", ".")
    d.text((PAD + 30, y + 72), "Orçamentos: %d  ·  %s" % (dados.get("orcamentos", 0), _rs(dados.get("orcamentos_centavos"))), font=_font("s", 23), fill=FG)
    vt = "Vendas: %d  ·  %s" % (dados.get("vendas", 0), _rs(dados.get("vendas_centavos")))
    d.text((PAD + 30, y + 108), vt, font=_font("s", 23), fill=OK if dados.get("vendas") else BAD)
    if dados.get("vendas_itens"):
        d.text((PAD + 40 + d.textlength(vt, font=_font("s", 23)), y + 111), corta_global(d, "  " + ", ".join(dados["vendas_itens"]), W - 2 * PAD - 80 - d.textlength(vt, font=_font("s", 23))),
               font=_font("r", 19), fill=MUT)
    y += h + 18

    # furos
    furos = [("Leads SEM próximo passo no CRM", dados.get("sem_tarefa", 0), dados.get("sem_tarefa_nomes") or "", BAD),
             ("Leads esperando resposta (agir hoje)", dados.get("sem_resposta", 0), dados.get("sem_resposta_nomes") or "", MID),
             ("Leads sem resposta há mais de 48h", dados.get("sem_resposta_48h_mais", 0), "esfriando", BAD),
             ("Clientes esperando resposta", dados.get("sem_resposta_clientes", 0), "", MID),
             ("Novos de ontem sem oportunidade no CRM", dados.get("sem_oportunidade", 0), "", BAD)]
    cad = dados.get("cadencia_hoje") or {}
    if cad:
        furos.append(("Cadência de hoje (tarefas no IDM)", sum(cad.values()),
                      " · ".join("%s %d" % (k if str(k).startswith("sem") else str(k).split()[0], v) for k, v in sorted(cad.items(), key=lambda x: -x[1])), MID))
    linhas = []
    for lab, n, sub, cor in furos:
        subl = _wrap(d, sub, _font("r", 19), W - 2 * PAD - 220)[:2] if sub else []
        linhas.append((lab, n, subl, cor if n else OK))
    h = 80 + sum(54 + 24 * len(s) for _, _, s, _ in linhas)
    card(y, h, BAD)
    d.text((PAD + 40, y + 26), "Furos para cobrar hoje", font=_font("b", 27), fill=FG)
    yy = y + 76
    for k, (lab, n, subl, cor) in enumerate(linhas):
        if k:
            d.line([PAD + 40, yy - 8, W - PAD - 30, yy - 8], fill=LINE, width=2)
        d.text((PAD + 40, yy + 4), lab, font=_font("r", 25), fill=FG)
        nt = str(n)
        d.text((W - PAD - 30 - d.textlength(nt, font=_font("b", 32)), yy), nt, font=_font("b", 32), fill=cor)
        for j, ln in enumerate(subl):
            d.text((PAD + 40, yy + 38 + j * 24), ln, font=_font("r", 19), fill=MUT)
        yy += 54 + 24 * len(subl)
    y += h + 18

    # notas
    notas = dados.get("notas_atendente") or []
    if notas:
        h = 90 + 50 * len(notas[:6]) + 10
        card(y, h)
        d.text((PAD + 30, y + 24), "Nota de abordagem", font=_font("b", 27), fill=FG)
        d.text((PAD + 30 + d.textlength("Nota de abordagem", font=_font("b", 27)) + 14, y + 31), "0 a 6 · conversas de ontem",
               font=_font("r", 20), fill=MUT)
        yy = y + 80
        for nt in notas[:6]:
            n = float(nt.get("nota") or 0)
            d.text((PAD + 30, yy), "%s (%d)" % (nt.get("atendente"), nt.get("conversas") or 0), font=_font("s", 24), fill=FG)
            bx0, bx1 = PAD + 250, W - PAD - 120
            d.rounded_rectangle([bx0, yy + 4, bx1, yy + 30], radius=13, fill=SOFT["bar"])
            d.rounded_rectangle([bx0, yy + 4, bx0 + max(26, int((bx1 - bx0) * n / 6.0)), yy + 30], radius=13, fill=_cor_nota(n))
            v = _num(n)
            d.text((W - PAD - 30 - d.textlength(v, font=_font("b", 28)), yy - 2), v, font=_font("b", 28), fill=_cor_nota(n))
            yy += 50
        y += h + 18

    # termometro
    c = dados.get("termometro") or {}
    pend = dados.get("termometro_pendentes") or {}
    if c:
        h = 230
        card(y, h)
        d.text((PAD + 30, y + 24), "Termômetro agora", font=_font("b", 27), fill=FG)
        tiles = [("Quentes", "quente", BAD, "bad"), ("Mornos", "morno", MID, "mid"), ("Frios", "frio", BLUE, "blue"), ("Agendados", "agendado", OK, "ok")]
        if "responder_agora" in c:      # 01/12: coluna Responder agora
            tiles = [("Responder", "responder_agora", BAD, "bad")] + tiles
        tw = (W - 2 * PAD - 60 - (len(tiles) - 1) * 12) // len(tiles)
        for i, (lab, k, cor, soft) in enumerate(tiles):
            x = PAD + 30 + i * (tw + 12)
            d.rounded_rectangle([x, y + 76, x + tw, y + 206], radius=18, fill=SOFT[soft])
            v = str(c.get(k, 0))
            d.text((x + (tw - d.textlength(v, font=_font("b", 46))) / 2, y + 86), v, font=_font("b", 46), fill=cor)
            d.text((x + (tw - d.textlength(lab, font=_font("s", 21))) / 2, y + 142), lab, font=_font("s", 21), fill=FG)
            if k in pend:
                p = "%d a agir" % pend.get(k, 0)
                d.text((x + (tw - d.textlength(p, font=_font("r", 17))) / 2, y + 172), p, font=_font("r", 17), fill=MUT)
        y += h + 18

    # rodape
    al = dados.get("alertas") or []
    saude = "Todas as fontes OK" if not al else ("Atenção: " + str(al[0])[:60])
    d.ellipse([PAD + 6, y + 10, PAD + 22, y + 26], fill=OK if not al else BAD)
    d.text((PAD + 32, y + 4), saude, font=_font("r", 20), fill=MUT)
    r = "Responda ok para manter o canal aberto"
    d.text((W - PAD - 6 - d.textlength(r, font=_font("r", 20)), y + 4), r, font=_font("r", 20), fill=MUT)
    y += 48

    img = img.crop((0, 0, W, y))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ============================================================================ v2 (15/11/2026)
# Mesmo padrao visual (cabecalho verde, cards brancos, fontes Inter), conteudo = TEXTO do Diario v2.
# Desenha a partir do texto para imagem e texto nunca divergirem.
import re as _re

_RX_LIN = _re.compile(r"^(?P<ind>\s*)(?P<num>[^·•_*]+?) · (?P<lab>.+?)(?: · (?P<pct>\d+)%)?(?: \((?P<var>[+-]?\d+)\))?$")
_EMO = _re.compile("[\U0001F300-\U0001FAFF☀-➿️]")
_PULA = ("_gerado", "_Responda", "Saúde:")

def _limpa(t):
    return _EMO.sub("", t).replace("*", "").strip()

def _blocos(texto):
    """[(titulo, [linhas])] a partir do texto do Diario."""
    out, cur = [], None
    for ln in (texto or "").split("\n"):
        s = ln.rstrip()
        if not s.strip() or s.strip().startswith(_PULA) or s.startswith("*IDM"):
            continue
        if s.startswith("*") and s.endswith("*") and not s.startswith("* "):
            cur = (_limpa(s), [])
            out.append(cur)
            continue
        if cur is None:
            cur = ("", [])
            out.append(cur)
        cur[1].append(s)
    return out

def _tom(titulo):
    t = titulo.lower()
    if "cobrar" in t or "atenção" in t or "sem oportunidade" in t:
        return BAD, SOFT["bad"]
    if "conferir" in t or "atendimento" in t or "cadência" in t:
        return MID, None
    return None, None

def render_v2(dados, texto, dia_iso, gerado_txt=""):
    import datetime as _dt
    dd = _dt.date.fromisoformat(dia_iso)
    img = Image.new("RGB", (W, 9000), BG)
    d = ImageDraw.Draw(img)
    y = PAD
    # cabecalho (mesmo padrao)
    d.rounded_rectangle([PAD, y, W - PAD, y + 190], radius=28, fill=BRAND)
    d.text((PAD + 40, y + 32), "IDM  ·  DIÁRIO COMERCIAL", font=_font("s", 22), fill=(190, 214, 207))
    d.text((PAD + 40, y + 66), "%s, %s" % (DIAS[dd.weekday()], dd.strftime("%d/%m")), font=_font("b", 54), fill=(255, 255, 255))
    d.text((PAD + 40, y + 140), gerado_txt or "dados do banco do IDM", font=_font("r", 21), fill=(190, 214, 207))
    y += 190 + 18
    if dados.get("aviso"):
        h = 70
        d.rounded_rectangle([PAD, y, W - PAD, y + h], radius=22, fill=SOFT["bad"])
        d.text((PAD + 30, y + 20), corta_global(d, "Dados incompletos: não usar para cobrança (%s)" % "; ".join(dados["aviso"]), W - 2 * PAD - 60),
               font=_font("s", 22), fill=BAD)
        y += h + 18
    # KPIs (mesmo padrao)
    kw = (W - 2 * PAD - 3 * 16) // 4
    t1 = dados.get("t1_mediana_min")
    kpis = [("Leads novos", str(dados.get("leads_novos", 0)), FG, "%d cliente(s) · %d a conferir" % (dados.get("clientes_voltaram", 0), dados.get("conferir", 0))),
            ("Sem origem", str(dados.get("nao_informada", 0)), BAD if dados.get("nao_informada") else OK, "cobrar a equipe"),
            ("Avaliações", str((dados.get("avaliacoes_presencial") or 0) + (dados.get("avaliacoes_online") or 0)), FG,
             "%d presencial · %d on-line" % (dados.get("avaliacoes_presencial") or 0, dados.get("avaliacoes_online") or 0)),
            ("Vendas", str(dados.get("vendas", 0)), OK if dados.get("vendas") else BAD, "%d orçamento(s)" % dados.get("orcamentos", 0))]
    for i, (lab, val, cor, sub) in enumerate(kpis):
        x = PAD + i * (kw + 16)
        d.rounded_rectangle([x, y, x + kw, y + 170], radius=22, fill=CARD)
        d.text((x + 22, y + 22), lab, font=_font("s", 21), fill=MUT)
        fv = _font("b", 50 if d.textlength(val, font=_font("b", 50)) < kw - 40 else 38)
        d.text((x + 22, y + 56), val, font=fv, fill=cor)
        for j, ln in enumerate(_wrap(d, sub, _font("r", 18), kw - 40)[:2]):
            d.text((x + 22, y + 118 + j * 22), ln, font=_font("r", 18), fill=MUT)
    y += 170 + 18

    ROW, SUB, BUL, SUBT = 46, 34, 34, 36
    for titulo, linhas in _blocos(texto):
        if titulo.startswith("Chegadas"):
            pass
        cor_b, fundo = _tom(titulo)
        # mede
        h = 80
        for ln in linhas:
            s = ln.strip()
            if s.startswith("•"):
                h += BUL * len(_wrap(d, _limpa(s[1:]), _font("r", 21), W - 2 * PAD - 100))
            elif s.startswith("_"):
                h += SUBT
            elif ln.startswith("   "):
                h += SUB
            else:
                h += ROW
        h += 14
        d.rounded_rectangle([PAD, y, W - PAD, y + h], radius=22, fill=fundo or CARD)
        if cor_b and not fundo:
            d.rounded_rectangle([PAD, y, PAD + 10, y + h], radius=5, fill=cor_b)
        d.text((PAD + 30, y + 24), titulo, font=_font("b", 27), fill=cor_b if fundo else FG)
        yy = y + 76
        for ln in linhas:
            s = ln.strip()
            if s.startswith("•"):
                for k, w in enumerate(_wrap(d, _limpa(s[1:]), _font("r", 21), W - 2 * PAD - 100)):
                    d.text((PAD + 40, yy), ("• " if k == 0 else "  ") + w, font=_font("r", 21), fill=FG)
                    yy += BUL
                continue
            if s.startswith("_"):
                d.text((PAD + 30, yy + 6), s.strip("_"), font=_font("s", 20), fill=MUT)
                yy += SUBT
                continue
            m = _RX_LIN.match(ln)
            sub = ln.startswith("   ")
            if not m:
                d.text((PAD + (60 if sub else 30), yy + 4), corta_global(d, _limpa(s), W - 2 * PAD - 80), font=_font("r", 21), fill=FG)
                yy += SUB if sub else ROW
                continue
            num, lab, pct, var = m.group("num").strip(), _limpa(m.group("lab")), m.group("pct"), m.group("var")
            if sub:
                d.text((PAD + 70, yy + 2), num, font=_font("s", 19), fill=MUT)
                d.text((PAD + 130, yy + 2), corta_global(d, lab, W - 2 * PAD - 180), font=_font("r", 19), fill=MUT)
                yy += SUB
                continue
            fn = _font("b", 28)
            d.text((PAD + 30, yy), num, font=fn, fill=cor_b or FG)
            x0 = PAD + 30 + max(90, int(d.textlength(num, font=fn)) + 22)
            if pct is not None:
                labw = 330
                d.text((x0, yy + 4), corta_global(d, lab, labw), font=_font("s", 21), fill=FG)
                bx0, bx1 = x0 + labw + 16, W - PAD - 160
                d.rounded_rectangle([bx0, yy + 8, bx1, yy + 30], radius=11, fill=SOFT["bar"])
                p = int(pct)
                cor = MID if "Sem origem" in lab else (BRAND if "Tráfego" in lab else OK)
                if p:
                    d.rounded_rectangle([bx0, yy + 8, bx0 + max(22, int((bx1 - bx0) * p / 100.0)), yy + 30], radius=11, fill=cor)
                pt = "%d%%" % p
                d.text((W - PAD - 150, yy + 3), pt, font=_font("s", 21), fill=FG)
                if var is not None:
                    v = int(var)
                    vt = ("+%d" % v) if v > 0 else str(v)
                    d.text((W - PAD - 30 - d.textlength(vt, font=_font("s", 21)), yy + 3), vt, font=_font("s", 21),
                           fill=OK if v > 0 else (BAD if v < 0 else MUT))
            else:
                d.text((x0, yy + 4), corta_global(d, lab, W - x0 - PAD - 30), font=_font("s", 22), fill=FG)
            yy += ROW
        y += h + 18

    al = dados.get("alertas") or []
    saude = "Todas as fontes OK" if not al else ("Atenção: " + str(al[0])[:60])
    d.ellipse([PAD + 6, y + 10, PAD + 22, y + 26], fill=OK if not al else BAD)
    d.text((PAD + 32, y + 4), saude, font=_font("r", 20), fill=MUT)
    r = "Responda ok para manter o canal aberto"
    d.text((W - PAD - 6 - d.textlength(r, font=_font("r", 20)), y + 4), r, font=_font("r", 20), fill=MUT)
    y += 48
    img = img.crop((0, 0, W, y))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
