# -*- coding: utf-8 -*-
"""Testes automaticos da regra unica de origem (roda no GitHub, sem dado de paciente: tudo inventado).
Regra do Xandao (03/12): lead continua lead ate a 1a compra; agendar/cortesia/orcamento nao e compra;
quem perdeu e voltou por outro canal e lead de novo e a origem nova vale para essa chegada."""
import os, sys, types, json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import origem_regra as R

FALHAS = []
def ok(cond, nome):
    print(("ok    " if cond else "FALHOU") + "  " + nome)
    if not cond:
        FALHAS.append(nome)

def opp(uuid, quando, funil="LEADS"):
    return {"uuid": uuid, "created_at": quando, "pipeline_name": funil}

def m(quando, de, txt):
    return (quando, de, txt)

# 1) paciente no CE so por agendamento (sem compra): continua lead, vale a 1a mensagem
fi = {"primeira_msg_lead": "Oi, vim pela bio", "origem_codigo": "organico_bio"}
r = R.avaliar(fi, [m("2026-11-03T13:00:00", "lead", "Oi, vim pela bio")], [opp("a", "2026-11-03T14:00:00Z")], None, None, "", [])
ok(r["origem"] == "Página Bio" and r["grupo"] == "mkt", "agendou sem comprar continua lead (Bio)")

# 2) comprou DEPOIS de chegar: a chegada continua com a origem do lead (nao vira Base)
compra_depois = [R._utc("2026-11-20T15:00:00Z")]
r = R.avaliar(fi, [m("2026-11-03T13:00:00", "lead", "Oi, vim pela bio")], [opp("a", "2026-11-03T14:00:00Z")], None, None, "", compra_depois)
ok(r["origem"] == "Página Bio", "compra depois da chegada conta para a origem da chegada")

# 3) perdeu e voltou por indicacao: 1a chegada Instagram, 2a chegada Indicacao
fi3 = {"primeira_msg_lead": "Te vi no instagram", "origem_codigo": "organico_instagram"}
ms3 = [m("2026-06-01T10:00:00", "lead", "Te vi no instagram"), m("2026-06-01T11:00:00", "equipe", "Que bom!"),
       m("2026-12-01T10:00:00", "lead", "Oi! Fui indicada pela minha amiga Carla")]
r = R.avaliar(fi3, ms3, [opp("a", "2026-06-01T12:00:00Z"), opp("b", "2026-12-01T12:00:00Z")], None, None, "", [])
ok(len(r["chegadas"]) == 2, "duas oportunidades = duas chegadas")
ok(r["chegadas"][0]["origem"] == "Instagram", "1a chegada mantem Instagram")
ok(r["chegadas"][1]["origem"] == "Indicação" and r["origem"] == "Indicação", "2a chegada (voltou por indicacao) = Indicacao")
ok(R.da_oportunidade(r, "a")["origem"] == "Instagram", "CE: oportunidade 'a' le a 1a chegada")
ok(R.da_chegada(r, "2026-12-01")["uuid"] == "b", "painel: chegada de dezembro le a 2a chegada")
ok(R.da_chegada(r, "2026-06-01")["uuid"] == "a", "painel: chegada de junho le a 1a chegada")

# 4) comprou na 1a chegada e voltou depois: 2a chegada = Base de clientes
compra = [R._utc("2026-06-10T15:00:00Z")]
r = R.avaliar(fi3, ms3[:2] + [m("2026-12-01T10:00:00", "lead", "Oi, queria marcar de novo")],
              [opp("a", "2026-06-01T12:00:00Z"), opp("b", "2026-12-01T12:00:00Z", "CLIENTES ATIVOS")], None, None, "", compra)
ok(r["chegadas"][0]["origem"] == "Instagram", "a chegada em que comprou continua Instagram")
ok(r["chegadas"][1]["origem"] == "Base de clientes", "voltou depois de comprar = Base")

# 5) cliente que voltou pelo anuncio (TimTim): Trafego Pago, grupo reativacao
fi5 = {"campanha_tintim": "CAM 11 - corporal"}
r = R.decide(fi5, [m("2026-12-01T10:00:00", "lead", "Oi")], cliente="compra no CE em 10/06/2026")
ok(r["origem"] == "Tráfego Pago" and r["grupo"] == "reativacao", "cliente + anuncio rastreado = Trafego (reativacao)")

# 6) sistema antigo (Zandu/CRM/Lipari) = cliente
r = R.avaliar({}, [m("2026-12-01T10:00:00", "lead", "Oi")], [opp("a", "2026-12-01T12:00:00Z")], None, None, "Zandu", [])
ok(r["origem"] == "Base de clientes", "veio do Zandu = Base")

# 7) indicacao: frases que NAO sao indicacao da clinica
for frase in ["fui indicada para fazer drenagem", "o medico me indicou 10 sessoes", "por indicação do médico para fazer drenagem"]:
    r = R.decide({}, [m("2026-12-01T10:00:00", "lead", frase)])
    ok(r["origem"] != "Indicação", "nao e indicacao: " + frase)
for frase in ["A Dra Ana me indicou vocês", "vim pela indicação da Jessica", "Fui indicada pela minha prima"]:
    r = R.decide({}, [m("2026-12-01T10:00:00", "lead", frase)])
    ok(r["origem"] == "Indicação", "e indicacao: " + frase)

# 8) indicacao dita depois ganha do canal da 1a mensagem; frase do anuncio ganha da indicacao
r = R.decide({"primeira_msg_lead": "Vim pelo Direct", "origem_codigo": "organico_instagram"},
             [m("1", "lead", "Vim pelo Direct"), m("2", "lead", "vim pela indicação da Jessica")])
ok(r["origem"] == "Indicação", "indicacao ganha do canal da 1a mensagem")
r = R.decide({"primeira_msg_lead": "Vi o anuncio", "origem_codigo": "trafego_pago"},
             [m("1", "lead", "Vi o anuncio"), m("2", "lead", "fui indicada pela minha amiga")])
ok(r["origem"] == "Tráfego Pago", "frase do anuncio ganha da indicacao")

# 9) 1a mensagem ganha do TimTim; TimTim vale quando a 1a mensagem nao diz nada
r = R.decide({"primeira_msg_lead": "vim pela bio", "origem_codigo": "organico_bio", "campanha_tintim": "CAM 08"}, [])
ok(r["origem"] == "Página Bio", "1a mensagem ganha do TimTim")
r = R.decide({"primeira_msg_lead": "Oi", "origem_codigo": "nao_informada", "campanha_tintim": "CAM 09 reativacao"}, [m("1", "lead", "Oi")])
ok(r["origem"] == "Tráfego Pago" and r["grupo"] == "reativacao", "TimTim CAM 09 = reativacao")

# 10) ChatGPT na conversa; resposta a "como conheceu"
r = R.decide({}, [m("1", "lead", "Oi"), m("2", "lead", "fiz uma busca pelo chat e achei voces")])
ok(r["origem"] == "IA (ChatGPT)", "busca pelo chat = IA (ChatGPT)")
r = R.decide({}, [m("1", "lead", "Oi"), m("2", "equipe", "Como você conheceu o Instituto?"), m("3", "lead", "pelo google")])
ok(r["origem"] == "Google", "resposta a 'como conheceu'")

# 11) TimTim e IA da ficha so valem na 1a chegada
r = R.avaliar({"campanha_tintim": "CAM 11", "ia": {"origem_declarada": "anuncio"}},
              [m("2026-06-01T10:00:00", "lead", "Oi"), m("2026-12-01T10:00:00", "lead", "Oi de novo")],
              [opp("a", "2026-06-01T12:00:00Z"), opp("b", "2026-12-01T12:00:00Z")], None, None, "", [])
ok(r["chegadas"][0]["origem"] == "Tráfego Pago" and r["chegadas"][1]["origem"] is None, "TimTim da ficha so na 1a chegada")

# 12) correcao da gestao vale para a chegada anterior a correcao
ovr = {"bucket": "rel", "prova": "indicacao da cliente X", "em": "2026-07-01T10:00:00Z"}
r = R.avaliar(fi3, ms3, [opp("a", "2026-06-01T12:00:00Z"), opp("b", "2026-12-01T12:00:00Z")], ovr, None, "", [])
ok(r["chegadas"][0]["forca"] == "gestao" and r["chegadas"][1]["forca"] != "gestao", "correcao da gestao so na chegada certa")

# 12b) achados da conferencia no servidor (03/12)
r = R.decide({}, [m("1", "lead", "Oi"), m("2", "lead", "foi pelo Chart GPT, pesquisei e ele me indicou voces")])
ok(r["origem"] == "IA (ChatGPT)", "'o ChatGPT me indicou voces' (escrito Chart GPT) = IA, nao indicacao")
r = R.avaliar({}, [m("2026-12-01T10:00:00", "lead", "Oi")], [opp("a", "2026-12-01T12:00:00Z")], None, None, "CliniCRM", [])
ok(r["origem"] != "Base de clientes", "cadastro 'CliniCRM' (feito no proprio CE) nao e cliente antigo")
r = R.avaliar({}, [m("2026-12-01T10:00:00", "lead", "Oi")], [opp("a", "2026-12-01T12:00:00Z")], None, None, "CRM + Zandu + Agendamento", [])
ok(r["origem"] == "Base de clientes", "'CRM + Zandu + Agendamento' e cliente antigo")

# 12c) oportunidade aberta no dia da venda: a 1a compra nao torna a propria chegada "Base"
r = R.avaliar(fi, [m("2026-10-28T13:00:00", "lead", "Oi, vim pela bio")], [opp("a", "2026-11-04T18:00:00Z")], None, None, "",
              [R._utc("2026-11-04T12:00:00Z")])
ok(r["origem"] == "Página Bio", "oportunidade aberta no dia da venda continua com a origem do lead")

# 12d) marca "comprou" para o termometro (cliente = compra de verdade ou sistema antigo)
r = R.avaliar(fi, [m("2026-10-28T13:00:00", "lead", "Oi")], [opp("a", "2026-10-28T18:00:00Z")], None, None, "", [])
ok(r["comprou"] is False, "agendou sem comprar: comprou = nao")
r = R.avaliar(fi, [m("2026-10-28T13:00:00", "lead", "Oi")], [opp("a", "2026-10-28T18:00:00Z")], None, None, "", [R._utc("2026-11-04T12:00:00Z")])
ok(r["comprou"] is True and r["primeira_compra"].startswith("2026-11-04"), "comprou depois: comprou = sim")
r = R.avaliar({}, [m("2026-10-28T13:00:00", "lead", "Oi")], [], None, None, "CRM + Zandu", [])
ok(r["comprou"] is True, "Zandu: comprou = sim")

# 13) fora da conta
r = R.decide({"tipo_contato": "fornecedor_parceiro"}, [m("1", "lead", "vi seu anuncio")])
ok(r["grupo"] == "fora", "fornecedor fica fora")
r = R.decide({"fone": "1148631848", "tipo_contato": "cliente"}, [m("1", "equipe", "Como você conheceu?"), m("2", "lead", "indicação da amiga")])
ok(r["grupo"] == "fora", "telefone da equipe fica fora mesmo com a IA dizendo cliente")
ok(R._f10("5511948631848") == "1148631848", "telefone com 55 e 9 vira a chave de 10 digitos")

# 14) compra no CE: so venda ou pagamento com valor > 0 (agendamento, cortesia R$ 0 e comanda avulsa sem pagar nao contam)
EV = [
    {"type": "order_created", "created_at": "2026-11-05 10:00:00", "metadata": json.dumps({"type": "order", "final_amount": 15000})},
    {"type": "order_created", "created_at": "2026-11-06 10:00:00", "metadata": json.dumps({"type": "sale", "final_amount": 0})},
    {"type": "consultation_created", "created_at": "2026-11-04 10:00:00", "metadata": "{}"},
    {"type": "order_created", "created_at": "2026-11-20 10:00:00", "metadata": json.dumps({"type": "sale", "final_amount": 47855})},
    {"type": "title_parcel_received", "created_at": "2026-11-25 10:00:00", "metadata": json.dumps({"final_amount": 20000})},
]
falso = types.ModuleType("donos")
falso._req = lambda met, path, body=None: ({"data": {"origin": "Instagram"}} if path.startswith("person/patient") else {"data": EV})
sys.modules["donos"] = falso
orig, compras = R.compras_ce(123)
ok(len(compras) == 2, "so 2 compras: venda R$ 478,55 e pagamento R$ 200")
ok(compras[0] == R._utc("2026-11-20T13:00:00Z"), "data da compra convertida de SP para UTC")
ok(R.cliente_antes(orig, compras, R._utc("2026-11-10T12:00:00Z")) is None, "antes da 1a compra ainda e lead")
ok(R.cliente_antes(orig, compras, R._utc("2026-12-01T12:00:00Z")) is not None, "depois da compra e cliente")

# 15) atendimento avulso pago: comanda avulsa > 0 + pagamento recebido no mesmo dia (o CE grava o pagamento sem valor)
EV2 = [
    {"type": "order_created", "created_at": "2026-08-17 12:40:30", "metadata": json.dumps({"type": "order", "final_amount": 18000})},
    {"type": "title_parcel_received", "created_at": "2026-08-17 12:43:21", "metadata": "[]"},
    {"type": "order_created", "created_at": "2026-10-19 19:32:35", "metadata": json.dumps({"type": "order", "final_amount": 0})},
    {"type": "title_parcel_received", "created_at": "2026-10-19 19:32:35", "metadata": json.dumps({"final_amount": 0})},
    {"type": "order_created", "created_at": "2026-10-25 10:00:00", "metadata": json.dumps({"type": "order", "final_amount": 9000})},
]
c2 = R.compras_de(EV2)
ok(len(c2) == 1, "avulso pago conta (1); cortesia R$ 0 e comanda sem pagamento nao")
ok(bool(c2) and c2[0] == R._utc("2026-08-17T15:40:30Z"), "data do avulso pago convertida de SP para UTC")

print("\n%d falha(s)" % len(FALHAS))
sys.exit(1 if FALHAS else 0)
