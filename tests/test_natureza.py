"""Natureza da receita da família nova (app/importacao/natureza.py)."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import models as m
from app.fontes.varejofacil import FonteVarejoFacil
from app.importacao import natureza, servico
from app.main import criar_app
from app.parametros import PADROES, carregar
from tests.conftest import PARAMS_FAMILIA, TABELAS_PIS_COFINS, configurar
from tests.test_importacao import campos_basicos, imposto_vf, preparar, produto_vf


def cerveja_vf(fake_vf, id_=1, natureza_vf=918):
    """Como o produto 178389 do VF (docs/testes-postman): PIS 08 e COFINS 09, saída 06, natureza 918."""
    produto_vf(fake_vf, id_, "CERV EISENBAHN PIL 355ML LN", ncmId="22030000", naturezaDeImpostoFederalId=natureza_vf,
               itensImpostosFederais=[{"id": "08"}, {"id": "09"}])
    fake_vf.impostos["08"] = imposto_vf("08", "PIS", "70", "06")
    fake_vf.impostos["09"] = imposto_vf("09", "COFINS", "70", "06")


def campos_cerveja(**extra):
    return campos_basicos(**{"descricao_reduzida": "CERV EISENBAHN PIL 355", "familia_nome": "CERV EISENBAHN PIL 355ML",
                             "ncm": "22030000", "cst_pis_entrada": "70", "cst_pis_saida": "06",
                             "cst_cofins_entrada": "70", "cst_cofins_saida": "06", "natureza_receita": "530", **extra})


def leituras_das_tabelas(fake_consinco) -> int:
    return sum(r.url.path.endswith("/Tributacao/tabela-pis-cofins") for r in fake_consinco.requisicoes)


def test_tabela_vem_do_cst_de_saida_e_o_codigo_e_comparado_como_numero():
    do_04 = natureza.tabelas_do_cst(TABELAS_PIS_COFINS, "04")
    assert [t["codigo"] for t in do_04] == ["4.3.10", "4.3.11"]
    assert natureza.tabelas_do_cst(TABELAS_PIS_COFINS, "01") == [] and not natureza.usa_natureza("01")
    assert natureza.proposta_do_vf(do_04, "4") == "424"  # o VF tem 4; o Consinco, "004"
    assert natureza.proposta_do_vf(do_04, "101") == ""  # está nas duas tabelas do CST 04: o operador escolhe
    assert "(4.3.10 e 4.3.11)" in natureza.aviso(do_04, "04", "", "101", True)

    do_06 = natureza.tabelas_do_cst(TABELAS_PIS_COFINS, "06")
    assert natureza.proposta_do_vf(do_06, "4") == ""
    assert "não está nas tabelas do CST de saída 06" in natureza.aviso(do_06, "06", "", "4", True)
    assert natureza.aviso(do_06, "06", "530", "918", True) is None
    assert "Diferente do Varejo Fácil, que tem a natureza 918" in natureza.aviso(do_06, "06", "162", "918", True)
    assert "não é das tabelas do CST de saída 06" in natureza.aviso(do_06, "06", "424", "918", True)
    assert "não tem natureza da receita" in natureza.aviso(do_06, "06", "", "", True)
    assert "preparada antes de 02/12/2026" in natureza.aviso(do_06, "06", "", "", False)
    # Sem o CST de saída do PIS, vale o da COFINS.
    assert natureza.cst_de_saida({"cst_pis_saida": "", "cst_cofins_saida": "06"}) == "06"
    assert [i["codigo"] for i in natureza.opcoes(do_06)[0]["itens"]] == ["105", "110", "918"]


async def test_le_do_vf_o_codigo_da_natureza(vf, fake_vf):
    cerveja_vf(fake_vf, 1)
    produto_vf(fake_vf, 2, "ARROZ", naturezaDeImpostoFederalId=0)  # 0 = não tem (CST 01)
    fonte = FonteVarejoFacil(vf)
    assert (await fonte.ler_item("1")).natureza_receita == "918"
    assert (await fonte.ler_item("2")).natureza_receita == ""


async def test_proposta_vem_com_a_natureza_do_vf_na_tabela_do_cst(s, fabrica, vf, fake_vf, sessao_consinco, fake_consinco):
    cerveja_vf(fake_vf, 1)
    produto_vf(fake_vf, 2, "AZEITE")  # sem CST de PIS/COFINS
    propostas = await preparar(s, fabrica, vf, sessao_consinco, ["1", "2"])
    assert leituras_das_tabelas(fake_consinco) == 0  # preparar não lê as tabelas
    fonte = FonteVarejoFacil(vf)

    campos = await servico.montar_campos(s, propostas["1"], fonte, sessao_consinco)
    assert campos["cst_pis_saida"] == "06" and campos["natureza_receita"] == "530"
    tela = await natureza.para_tela(sessao_consinco, campos, propostas["1"].dados_fonte)
    assert [t["codigo"] for t in tela["tabelas"]] == ["4.3.13"] and tela["aviso"] is None
    assert leituras_das_tabelas(fake_consinco) == 1  # a tela usa a cópia

    campos = await servico.montar_campos(s, propostas["2"], fonte, sessao_consinco)
    assert campos["natureza_receita"] == ""
    tela = await natureza.para_tela(sessao_consinco, campos, propostas["2"].dados_fonte)
    assert tela["tabelas"] == [] and "sem CST de saída" in tela["mensagem"]


async def test_natureza_vai_num_patch_da_familia_mesmo_com_o_ipi_recusado(
        s, fabrica, vf, fake_vf, sessao_consinco, fake_consinco):
    await configurar(s, **PARAMS_FAMILIA)
    cerveja_vf(fake_vf, 1)
    proposta = (await preparar(s, fabrica, vf, sessao_consinco, ["1"]))["1"]
    fake_consinco.recusa_patch_ipi = True  # como no Consinco 26.01.37
    await servico.aprovar_e_gravar(s, proposta, campos_cerveja(), sessao_consinco, "varejofacil")

    produto, _origem, ipi, nat, _lista, _preco = fake_consinco.escritas
    assert "NatRec" not in produto.content.decode()  # o POST do SMProdutos não tem os campos
    assert json.loads(ipi.content)[0]["path"] == "/atualizNcmIpi"
    seq = proposta.aprovada["seq_familia"]
    assert nat.method == "PATCH" and nat.url.path.endswith("/api/v1/Familia") and nat.url.params["idFamilia"] == str(seq)
    assert json.loads(nat.content) == [{"op": "replace", "path": "/codNatRec", "value": 918},
                                       {"op": "replace", "path": "/seqNatRec", "value": 530}]
    assert (fake_consinco.familias[seq]["codNatRec"], fake_consinco.familias[seq]["seqNatRec"]) == (918, 530)
    assert proposta.aprovada["natureza"] == {"valor": "918", "id_item": 530, "tabela": "4.3.13", "situacao": "gravado"}
    assert "Natureza da receita: 918." in proposta.mensagem
    assert servico.ajustes_pendentes(proposta) == {"IPI conforme NCM": "N"}

    # Completar o cadastro: só o IPI vai de novo; a natureza já está na família.
    await servico.completar_familia(s, proposta, sessao_consinco, "varejofacil")
    assert [json.loads(e.content)[0]["path"] for e in fake_consinco.escritas[6:]] == ["/atualizNcmIpi"]


async def test_natureza_sem_resposta_e_conferida_antes_de_repetir(
        s, fabrica, vf, fake_vf, sessao_consinco, fake_consinco):
    await configurar(s, **PARAMS_FAMILIA, familia_ipi_conforme_ncm="")  # o único PATCH da família é o da natureza
    cerveja_vf(fake_vf, 1)
    proposta = (await preparar(s, fabrica, vf, sessao_consinco, ["1"]))["1"]
    fake_consinco.resposta_patch_familia = httpx.ReadTimeout("lento")
    await servico.aprovar_e_gravar(s, proposta, campos_cerveja(), sessao_consinco, "varejofacil")
    assert servico.ajustes_pendentes(proposta) == {"Natureza da receita": "918"}
    assert "Mas falta gravar: Natureza da receita" in proposta.mensagem

    # Na verdade tinha gravado: a nova tentativa confere e não envia de novo.
    fake_consinco.resposta_patch_familia = None
    fake_consinco.familias[proposta.aprovada["seq_familia"]].update(codNatRec=918, seqNatRec=530)
    antes = len(fake_consinco.escritas)
    await servico.completar_familia(s, proposta, sessao_consinco, "varejofacil")
    assert not servico.ajustes_pendentes(proposta) and len(fake_consinco.escritas) == antes


async def test_natureza_e_conferida_no_consinco_ao_aprovar(s, fabrica, vf, fake_vf, sessao_consinco, fake_consinco):
    await configurar(s, **PARAMS_FAMILIA)
    cerveja_vf(fake_vf, 1)
    proposta = (await preparar(s, fabrica, vf, sessao_consinco, ["1"]))["1"]
    casos = [
        (campos_cerveja(natureza_receita=""), "O CST de saída 06 pede a natureza da receita"),
        (campos_cerveja(natureza_receita="424"), "não é das tabelas do CST de saída 06"),  # a 004 é do CST 04
        (campos_cerveja(cst_pis_saida="01", cst_cofins_saida="01"), "O CST de saída 01 não usa natureza"),
    ]
    for campos, mensagem in casos:
        with pytest.raises(servico.ErroValidacao) as e:
            await servico.aprovar_e_gravar(s, proposta, campos, sessao_consinco, "varejofacil")
        assert mensagem in e.value.erros["natureza_receita"] and "Nada foi gravado" in e.value.erros["natureza_receita"]

    # Ao aprovar, as tabelas são lidas de novo (não vale a cópia da tela): o item 530 saiu do Consinco.
    await sessao_consinco.tabelas_pis_cofins()
    fake_consinco.tabelas_pis_cofins[3]["tabelaAuxiliarPCItens"] = []
    with pytest.raises(servico.ErroValidacao) as e:
        await servico.aprovar_e_gravar(s, proposta, campos_cerveja(), sessao_consinco, "varejofacil")
    assert "não é das tabelas do CST de saída 06" in e.value.erros["natureza_receita"]
    assert fake_consinco.escritas == [] and proposta.situacao == m.PENDENTE

    # Família existente: a natureza é da família, que já existe; nada é conferido nem enviado.
    lidas = leituras_das_tabelas(fake_consinco)
    await servico.aprovar_e_gravar(s, proposta, campos_cerveja(natureza_receita="", familia_modo="existente",
                                                               seq_familia="55"), sessao_consinco, "varejofacil")
    assert proposta.situacao == m.GRAVADO and "natureza" not in proposta.aprovada
    assert leituras_das_tabelas(fake_consinco) == lidas


async def test_cst_sem_natureza_nao_le_as_tabelas(s, fabrica, vf, fake_vf, sessao_consinco, fake_consinco):
    await configurar(s, **PARAMS_FAMILIA)
    produto_vf(fake_vf, 1, "AZEITE")
    proposta = (await preparar(s, fabrica, vf, sessao_consinco, ["1"]))["1"]
    await servico.aprovar_e_gravar(s, proposta, campos_cerveja(cst_pis_saida="01", cst_cofins_saida="01",
                                                               natureza_receita=""), sessao_consinco, "varejofacil")
    assert proposta.situacao == m.GRAVADO and "natureza" not in proposta.aprovada
    assert leituras_das_tabelas(fake_consinco) == 0


async def test_estruturais_manda_a_natureza_no_post_da_familia(s, fabrica, vf, fake_vf, sessao_consinco, fake_consinco):
    await configurar(s, **PARAMS_FAMILIA, cadastro_produto_api="estruturais")
    cerveja_vf(fake_vf, 1)
    proposta = (await preparar(s, fabrica, vf, sessao_consinco, ["1"]))["1"]
    await servico.aprovar_e_gravar(s, proposta, campos_cerveja(), sessao_consinco, "varejofacil")

    assert proposta.situacao == m.GRAVADO and not servico.ajustes_pendentes(proposta)
    familia = next(json.loads(r.content) for r in fake_consinco.escritas if r.url.path.endswith("/api/v1/Familia"))
    assert (familia["codNatRec"], familia["seqNatRec"]) == (918, 530)
    assert not any(r.method == "PATCH" for r in fake_consinco.escritas)


# ---------- código genérico do VF (natureza 2), trocado pelo NCM ----------

def shampoo_vf(fake_vf, id_=1, ncm="33051000"):
    """Como o produto 20274 do VF (29/12/2026): saída 04 e natureza 2."""
    produto_vf(fake_vf, id_, "SHAMPOO FATTORE PLASTIC 300ML", ncmId=ncm, naturezaDeImpostoFederalId=2,
               itensImpostosFederais=[{"id": "04"}, {"id": "05"}])
    fake_vf.impostos["04"] = imposto_vf("04", "PIS", "70", "04")
    fake_vf.impostos["05"] = imposto_vf("05", "COFINS", "70", "04")


def campos_shampoo(**extra):
    return campos_basicos(**{"descricao_reduzida": "SHAMP FATTORE 300ML", "familia_nome": "SHAMPOO FATTORE 300ML",
                             "ncm": "33051000", "cst_pis_entrada": "70", "cst_pis_saida": "04",
                             "cst_cofins_entrada": "70", "cst_cofins_saida": "04", "natureza_receita": "89", **extra})


def test_troca_do_codigo_generico_pelo_ncm():
    regras = natureza.regras_de_troca(PADROES["natureza_troca"][0])
    for ncm, esperado in [("33051000", "202"), ("3307.20.10", "202"), ("34011190", "202"), ("96032100", "202"),
                          ("30049099", "201"), ("96039000", ""), ("", "")]:
        assert natureza.trocar("2", ncm, "04", regras) == esperado, ncm
    assert natureza.trocar("4", "22030000", "04", regras) == "4"  # sem troca, o código do VF
    assert natureza.trocar("2", "33051000", "06", regras) == "2"  # a troca é da tabela 4.3.10 (CST 02 e 04)
    # O começo mais longo decide.
    assert natureza.trocar("2", "33051000", "04", natureza.regras_de_troca("2=201: 33; 2=202: 3305")) == "202"
    assert natureza.regras_de_troca("") == []
    for errado in ("2: 3305", "2=202", "2=202: xampu", "2=202 3305"):
        with pytest.raises(ValueError):
            natureza.regras_de_troca(errado)


async def test_proposta_do_shampoo_vem_com_a_202(s, fabrica, vf, fake_vf, sessao_consinco):
    shampoo_vf(fake_vf, 1)
    shampoo_vf(fake_vf, 2, "30049099")
    shampoo_vf(fake_vf, 3, "39241000")  # NCM sem troca combinada
    propostas = await preparar(s, fabrica, vf, sessao_consinco, ["1", "2", "3"])
    params, fonte = await carregar(s), FonteVarejoFacil(vf)
    esperado = {"1": ("89", None), "2": ("88", None), "3": ("", "não há troca para o NCM 39241000")}
    for chave, (item, aviso) in esperado.items():
        campos = await servico.montar_campos(s, propostas[chave], fonte, sessao_consinco)
        assert campos["natureza_receita"] == item
        tela = await natureza.para_tela(sessao_consinco, campos, propostas[chave].dados_fonte, params)
        assert (tela["aviso"] is None) if aviso is None else aviso in tela["aviso"]

    campos = await servico.montar_campos(s, propostas["1"], fonte, sessao_consinco)
    for item, aviso in [("426", "genérica"), ("88", "combinada em Configurações é a 202")]:
        tela = await natureza.para_tela(sessao_consinco, {**campos, "natureza_receita": item}, propostas["1"].dados_fonte, params)
        assert aviso in tela["aviso"]


async def test_codigo_generico_nao_e_gravado(s, fabrica, vf, fake_vf, sessao_consinco, fake_consinco):
    await configurar(s, **PARAMS_FAMILIA)
    shampoo_vf(fake_vf, 1)
    proposta = (await preparar(s, fabrica, vf, sessao_consinco, ["1"]))["1"]
    with pytest.raises(servico.ErroValidacao) as e:
        await servico.aprovar_e_gravar(s, proposta, campos_shampoo(natureza_receita="426"), sessao_consinco, "varejofacil")
    assert "natureza 002, que é genérica" in e.value.erros["natureza_receita"] and fake_consinco.escritas == []

    await servico.aprovar_e_gravar(s, proposta, campos_shampoo(), sessao_consinco, "varejofacil")
    familia = fake_consinco.familias[proposta.aprovada["seq_familia"]]
    assert (familia["codNatRec"], familia["seqNatRec"]) == (202, 89)


def test_configuracao_errada_da_troca_nao_e_salva(vf, consinco, database_url):
    with TestClient(criar_app(vf=vf, consinco=consinco, database_url=database_url)) as cliente:
        cliente.post("/entrar", data={"usuario": "fulano", "senha": "certa", "volta": "/"})
        r = cliente.post("/configuracoes", data={"natureza_troca": "2=202 3305", "precos_motivo": "MOTIVO NOVO"})
        assert "Nada foi salvo" in r.text and "2=202 3305" in r.text and "MOTIVO NOVO" not in r.text
        assert PADROES["natureza_troca"][0] in r.text
        r = cliente.post("/configuracoes", data={"natureza_troca": "2=202: 3305", "precos_motivo": "MOTIVO NOVO"})
        assert "Configurações salvas" in r.text and "MOTIVO NOVO" in r.text
