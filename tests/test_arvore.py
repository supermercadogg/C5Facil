"""Árvore mercadológica: só lê do Consinco e do VF, e o Claude (falso, por httpx2.MockTransport) só sugere."""

import json
import time

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import models as m
from app.arvore import classificacao as cl
from app.arvore import servico
from app.arvore import sugestoes as sug
from app.arvore.sugestoes import Arvore, Categoria, Familia, RespostaArvore
from app.ia.claude import Claude, ErroIA, custo
from app.main import criar_app
from tests.conftest import configurar


def cat(id_, nome, pai=None, nivel=1, aceita="N", status="A", tipo="M"):
    return {"idCategoria": id_, "nroDivisao": 1, "tipo": tipo, "nivelHierarquia": nivel, "descricao": nome,
            "aceitaFamilia": aceita, "idCategoriaPai": pai, "status": status, "caminhoCompleto": nome}


def vinculo(familia, categoria, status="A"):
    return {"idFamilia": familia, "idCategoria": categoria, "nroDivisao": 1, "status": status, "categoria": None}


def s_ia(acao, **campos):
    base = {"apelido": None, "categoria_id": None, "nome": None, "pai": None, "destino_id": None, "aceita_familia": None,
            "familias": [], "prioridade": "media", "motivo": "Porque sim."}
    return base | {"acao": acao} | campos


def resposta(*sugestoes) -> RespostaArvore:
    return RespostaArvore.model_validate({"resumo": "Resumo.", "sugestoes": list(sugestoes)})


class FakeClaude:
    """API da Anthropic: conta tokens e responde com `corpo` em streaming."""

    def __init__(self):
        self.corpo: dict | str = {"resumo": "A árvore está quase vazia.", "sugestoes": []}
        self.stop_reason = "end_turn"
        self.erro: tuple[int, str] | None = None
        self.falhar_apos: int | None = None  # número de pedidos aceitos antes de responder 500
        self.pedidos: list[httpx2.Request] = []

    def __call__(self, req: httpx2.Request) -> httpx2.Response:
        self.pedidos.append(req)
        if self.erro:
            return httpx2.Response(self.erro[0], json={"type": "error", "error": {"type": "x", "message": self.erro[1]}})
        if self.falhar_apos is not None and len(self.pedidos) > self.falhar_apos:
            return httpx2.Response(500, json={"type": "error", "error": {"type": "x", "message": "x"}})
        if req.url.path.endswith("/count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 50_000})
        corpo = self.corpo(req) if callable(self.corpo) else self.corpo
        texto = corpo if isinstance(corpo, str) else json.dumps(corpo)
        eventos = [
            ("message_start", {"message": {
                "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
                "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 50_000, "output_tokens": 1}}}),
            ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
            *(("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": texto[i:i + 40]}})
              for i in range(0, len(texto), 40)),
            ("content_block_stop", {"index": 0}),
            ("message_delta", {"delta": {"stop_reason": self.stop_reason, "stop_sequence": None},
                               "usage": {"output_tokens": 10_000}}),
            ("message_stop", {}),
        ]
        sse = "".join(f"event: {t}\ndata: {json.dumps({'type': t, **d})}\n\n" for t, d in eventos)
        return httpx2.Response(200, text=sse, headers={"content-type": "text/event-stream"})


@pytest.fixture
def fake_claude():
    return FakeClaude()


@pytest.fixture
def claude(fake_claude):
    return Claude("chave-de-teste", max_retries=0,
                  http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(fake_claude)))


def preencher(fake_consinco, fake_vf):
    fake_consinco.categorias = [
        cat(945, "MERCEARIA"), cat(950, "DOCES", 945, 2), cat(951, "CHOCOLATES", 950, 3, "S"),
        cat(960, "MATERIAL DE ESCRITORIO", None, 1, status="I"), cat(3, " A CLASSIFICAR", tipo="C"),
    ]
    fake_consinco.familia_categorias = [
        vinculo(46, 945), vinculo(46, 950), vinculo(46, 951), vinculo(46, 3), vinculo(55, 960), vinculo(55, 945, "I"),
    ]
    fake_vf.secoes = {
        "secoes": [{"id": 19, "descricao": "BOMBONIERE"}],
        "secoes/19/grupos": [{"id": 1, "grupoId": 77, "descricao": "DOCES", "secaoId": 19}],
        "secoes/19/grupos/1/subgrupos": [{"id": 2, "subgrupoId": 10418, "descricao": "BROWNIE"}],
    }


async def catalogo(s):
    s.add_all([m.CatalogoFamilia(id_familia=46, nome="CHOCOLATE NESTLE PRESTIGIO 33G", ncm="18063110"),
               m.CatalogoFamilia(id_familia=55, nome="OLEO DE SOJA", ncm="15079011")])
    s.add(m.CatalogoProduto(id_produto=6, id_familia=46, codigos=[{"tipo": "I", "codigo": "89838"}]))
    lote = m.Lote(tipo="importacao", fonte="varejofacil", criado_por="fulano")
    s.add(lote)
    await s.flush()
    s.add(m.Proposta(lote_id=lote.id, chave_fonte="89838",
                     dados_fonte={"detalhes": {"secaoId": 19, "grupoId": 1, "subgrupoId": 2}}))
    s.add(m.Proposta(lote_id=lote.id, chave_fonte="89839", dados_fonte={"detalhes": {}}))
    await s.commit()


async def ler(s, fabrica, sessao_consinco, vf):
    rodada = await servico.comecar(s, servico.LEITURA, "fulano")
    await servico.ler(rodada.id, sessao_consinco, vf, fabrica)
    await s.refresh(rodada)
    return rodada


async def analisar(s, fabrica, claude, **k):
    rodada, pedido = await servico.comecar_analise(s, claude, "fulano", **k)
    await servico.analisar(rodada.id, pedido, claude, fabrica)
    await s.refresh(rodada)
    return rodada


async def sugestoes_por_acao(s):
    s.expire_all()
    return {x.acao: x for x in (await s.scalars(select(m.ArvoreSugestao))).all()}


# --- leitura ---

async def test_le_a_arvore_e_a_categoria_mais_funda_de_cada_familia(fake_consinco, fake_vf, sessao_consinco, vf, fabrica, s):
    preencher(fake_consinco, fake_vf)
    rodada = await ler(s, fabrica, sessao_consinco, vf)

    assert rodada.situacao == "pronto", rodada.mensagem
    ids = set((await s.scalars(select(m.CatalogoCategoria.id_categoria))).all())
    assert ids == {945, 950, 951, 960}  # a 3 é da árvore do consumidor
    vinculos = dict((await s.execute(select(m.CatalogoFamiliaCategoria.id_familia,
                                            m.CatalogoFamiliaCategoria.id_categoria))).all())
    assert vinculos == {46: 951}  # a 55 só tem vínculo inativo ou com categoria inativa
    assert rodada.dados["varejo_facil"] == [{"codigo": "19", "nome": "BOMBONIERE"}, {"codigo": "19.1", "nome": "DOCES"},
                                            {"codigo": "19.1.2", "nome": "BROWNIE"}]
    assert fake_consinco.escritas == [] and all(r.method == "GET" for r in fake_vf.requisicoes)


async def test_leitura_vazia_mantem_a_arvore_anterior(fake_consinco, fake_vf, sessao_consinco, vf, fabrica, s):
    preencher(fake_consinco, fake_vf)
    await ler(s, fabrica, sessao_consinco, vf)
    fake_consinco.categorias = []
    rodada = await ler(s, fabrica, sessao_consinco, vf)

    assert rodada.situacao == "erro" and "arvore_tipo" in rodada.mensagem
    assert await s.scalar(select(func.count()).select_from(m.CatalogoCategoria)) == 4


async def test_uma_tarefa_de_cada_vez_e_a_interrompida_vira_erro(s):
    rodada = await servico.comecar(s, servico.LEITURA, "fulano")
    with pytest.raises(servico.Impedido, match="em andamento"):
        await servico.comecar(s, servico.LEITURA, "beltrano")
    await servico.marcar_interrompidas(s)
    await s.refresh(rodada)
    assert rodada.situacao == "erro" and "reiniciado" in rodada.mensagem


# --- conferência das sugestões ---

ARVORE = Arvore([Categoria(1, None, "MERCEARIA"), Categoria(2, 1, "DOCES"), Categoria(3, 2, "CHOCOLATES", True),
                 Categoria(4, 1, "BISCOITOS", True), Categoria(5, None, "BAZAR"), Categoria(6, 5, "ANTIGA", True, False)])
FAMILIAS = [Familia(10, "CHOC A", categoria=3), Familia(11, "BISC B", categoria=4), Familia(12, "PILHA C")]


def test_ramo_novo_guarda_o_pai_existente_e_os_novos():
    validas, descartadas = sug.conferir(resposta(
        s_ia("criar", apelido="N1", nome="Elétrica", pai="5", aceita_familia=False),
        s_ia("criar", apelido="N2", nome="pilhas  e baterias", pai="N1", aceita_familia=True, familias=[12, 999, 12]),
    ), ARVORE, FAMILIAS)
    assert descartadas == []
    assert [(x.nome, x.pai_id, x.pais_novos) for x in validas] == [("ELETRICA", 5, []), ("PILHAS E BATERIAS", 5, ["ELETRICA"])]
    assert validas[1].familias == [12] and validas[1].depois == "BAZAR › ELETRICA › PILHAS E BATERIAS"


@pytest.mark.parametrize("sugestao, motivo", [
    (s_ia("criar", nome="X" * 26, pai="1"), "mais de 25"),
    (s_ia("criar", nome="doces", pai="1"), "já existe DOCES"),
    (s_ia("criar", nome="NOVA", pai="77"), "não existe"),
    (s_ia("criar", nome="NOVA", pai="6"), "inativa"),
    (s_ia("criar", nome="NOVA", pai="N9"), "não existe"),
    (s_ia("criar", nome="NOVA", pai="N1", apelido="N1"), "não existe"),
    (s_ia("renomear", categoria_id=2, nome="Doces"), "já tem esse nome"),
    (s_ia("renomear", categoria_id=2, nome="BISCOITOS"), "já existe"),
    (s_ia("mover", categoria_id=2, pai="1"), "já está nesse lugar"),
    (s_ia("mover", categoria_id=1, pai="3"), "dentro dela mesma"),
    (s_ia("juntar", categoria_id=2, destino_id=3), "uma está dentro da outra"),
    (s_ia("juntar", categoria_id=3, destino_id=99), "não existe"),
    (s_ia("inativar", categoria_id=6), "inativa"),
])
def test_sugestao_que_nao_serve_e_descartada(sugestao, motivo):
    validas, descartadas = sug.conferir(resposta(sugestao), ARVORE, FAMILIAS)
    assert validas == [] and len(descartadas) == 1 and motivo in descartadas[0]


def test_sugestoes_que_se_contradizem():
    validas, descartadas = sug.conferir(resposta(
        s_ia("mover", categoria_id=2, pai="5"), s_ia("mover", categoria_id=5, pai="2"),  # um dentro do outro
        s_ia("juntar", categoria_id=4, destino_id=3), s_ia("renomear", categoria_id=4, nome="BOLACHAS"),
        s_ia("criar", nome="WAFER", pai="4"),
        s_ia("criar", apelido="N1", nome="N" * 30, pai="raiz"), s_ia("criar", nome="FILHA", pai="N1"),
    ), ARVORE, FAMILIAS)
    assert [x.acao for x in validas] == ["mover", "juntar"] and len(descartadas) == 5
    assert "1 família(s)" in validas[1].alerta


def test_mover_para_o_primeiro_nivel_e_alertas():
    validas, _ = sug.conferir(resposta(
        s_ia("mover", categoria_id=2, pai="raiz"), s_ia("criar", nome="COOKIES", pai="4", aceita_familia=True),
        s_ia("inativar", categoria_id=5)), ARVORE, FAMILIAS)
    mover, criar, inativar = validas
    assert (mover.antes, mover.depois) == ("MERCEARIA › DOCES", "DOCES") and "1 família(s)" in mover.alerta
    assert "deixar de aceitar" in criar.alerta
    assert inativar.depois == "Inativa" and inativar.alerta == ""


def test_arvore_com_ciclo_nao_trava_nem_some():
    a = Arvore([Categoria(1, 2, "A"), Categoria(2, 1, "B"), Categoria(3, None, "C")])
    assert {c.id for c in a.em_ordem()} == {1, 2, 3} and a.abaixo(1) == {2} and a.nivel(1) == 2


async def test_a_classificar_e_do_consinco(fake_consinco, fake_vf, sessao_consinco, vf, fabrica, s):
    """Como na tela Categorias do Consinco (Mix): "A CLASSIFICAR" com as famílias dentro e ramos de até 5 níveis."""
    fake_consinco.categorias = [
        cat(1, " A CLASSIFICAR", status="F"), cat(2, "FAMILIAS", 1, 2, "S"),
        cat(530, "PERECIVEIS"), cat(531, "ACOUGUE", 530, 2), cat(540, "AVES", 531, 3), cat(541, "AVES CONGELADAS", 540, 4),
        cat(542, "FRANGO INTEIRO", 541, 5, "S")]
    fake_consinco.familia_categorias = [
        vinculo(70, 1), vinculo(70, 2),  # ninguém classificou
        *(vinculo(71, c) for c in (530, 531, 540, 541, 542)), vinculo(71, 1, "I"), vinculo(71, 2, "I")]
    s.add_all([m.CatalogoFamilia(id_familia=70, nome="PAO DE ALHO"), m.CatalogoFamilia(id_familia=71, nome="FRANGO")])
    await s.commit()
    assert (await ler(s, fabrica, sessao_consinco, vf)).situacao == "pronto"

    d = await servico.dados(s)
    assert [c["nome"] for c in d["categorias"]] == ["A CLASSIFICAR", "FAMILIAS", "PERECIVEIS", "ACOUGUE", "AVES",
                                                    "AVES CONGELADAS", "FRANGO INTEIRO"]
    assert all(c["ativa"] for c in d["categorias"])
    assert [c["id"] for c in d["categorias"] if c["sistema"]] == [1, 2]
    assert {f["id"]: f["categoria"] for f in d["familias"]} == {70: 2, 71: 542}

    arvore, familias = await servico.arvore_da_copia(s), await servico.familias_da_copia(s)
    validas, descartadas = sug.conferir(resposta(
        s_ia("inativar", categoria_id=1), s_ia("renomear", categoria_id=2, nome="NOVAS"),
        s_ia("criar", nome="PADARIA", pai="1"), s_ia("mover", categoria_id=540, pai="2"),
        s_ia("mover", categoria_id=540, pai="530")), arvore, familias)
    assert [x.depois for x in validas] == ["PERECIVEIS › AVES"]
    assert len(descartadas) == 4 and all("do próprio Consinco" in x for x in descartadas)
    texto = sug.montar_texto(arvore, familias, [], "", [], [])
    assert "2 | 2 | sim | do sistema | 1 | A CLASSIFICAR › FAMILIAS" in texto


# --- Claude ---

async def test_pedido_ao_claude(claude, fake_claude):
    fake_claude.corpo = {"resumo": "Boa.", "sugestoes": [s_ia("inativar", categoria_id=6)]}
    r = await claude.perguntar("claude-opus-5-5", "sistema", "dados", RespostaArvore)
    assert r.conteudo.sugestoes[0].categoria_id == 6 and (r.uso.tokens_entrada, r.uso.saida) == (50_000, 10_000)
    pedido = fake_claude.pedidos[0]
    corpo = json.loads(pedido.content)
    assert corpo["model"] == "claude-opus-5-5" and corpo["stream"] is True and corpo["fallbacks"] == "default"
    assert corpo["output_config"]["format"]["type"] == "json_schema" and "server-side-fallback" in pedido.headers["anthropic-beta"]
    assert "thinking" not in corpo and "temperature" not in corpo
    assert custo("claude-opus-5-5", 50_000, 10_000) == pytest.approx(0.40) and custo("outro", 1, 1) is None


@pytest.mark.parametrize("preparar, mensagem", [
    (dict(erro=(401, "invalid x-api-key")), "ANTHROPIC_API_KEY"),
    (dict(erro=(404, "model")), "ia_modelo"),
    (dict(erro=(429, "devagar")), "pedidos demais"),
    (dict(erro=(400, "Your credit balance is too low")), "sem créditos"),
    (dict(erro=(529, "overloaded")), "erro 529"),
    (dict(stop_reason="refusal"), "se recusou"),
    (dict(stop_reason="max_tokens"), "tamanho máximo"),
    (dict(stop_reason="schema_enforcement_failed"), "fora do formato"),
    (dict(corpo='{"resumo": '), "fora do formato"),
])
async def test_erros_do_claude_viram_mensagem(claude, fake_claude, preparar, mensagem):
    for k, v in preparar.items():
        setattr(fake_claude, k, v)
    with pytest.raises(ErroIA, match=mensagem):
        await claude.perguntar("claude-opus-5-5", "sistema", "dados", RespostaArvore)


async def test_sem_chave_ou_desligado_nao_chama(claude, fake_claude, s):
    with pytest.raises(servico.Impedido, match="ANTHROPIC_API_KEY"):
        await servico.estimar(s, Claude(""))
    await configurar(s, ia_ligada="N")
    with pytest.raises(servico.Impedido, match="desligado"):
        await servico.estimar(s, claude)
    assert fake_claude.pedidos == []


# --- análise ---

async def test_analise_decisao_e_nova_leitura(fake_consinco, fake_vf, sessao_consinco, vf, fabrica, s, claude, fake_claude):
    preencher(fake_consinco, fake_vf)
    await catalogo(s)
    await ler(s, fabrica, sessao_consinco, vf)
    fake_claude.corpo = {"resumo": "Falta óleo.", "sugestoes": [
        s_ia("criar", nome="ÓLEOS", pai="945", aceita_familia=True, familias=[55], prioridade="alta"),
        s_ia("renomear", categoria_id=951, nome="CHOCOLATE"),
        s_ia("inativar", categoria_id=950),
        s_ia("criar", nome="Y" * 40, pai="945")]}
    # renomear e inativar se contradizem (951 fica dentro da 950): a renomear cai, junto com o nome longo.
    rodada = await analisar(s, fabrica, claude)

    assert rodada.situacao == "pronto", rodada.mensagem
    assert "2 sugestão(ões), 2 nova(s). 2 descartada(s)" in rodada.mensagem
    assert rodada.resumo == "Falta óleo." and rodada.custo == pytest.approx(0.40)
    assert "46 | CHOCOLATE NESTLE PRESTIGIO 33G | 18063110 | 951 | 19.1.2" in rodada.enviado
    assert "55 | OLEO DE SOJA | 15079011 | sem categoria |" in rodada.enviado and "19.1.2 | BROWNIE" in rodada.enviado
    por_acao = await sugestoes_por_acao(s)
    assert por_acao["criar"].nome == "OLEOS" and por_acao["criar"].familias == [55]

    # Nada mudou: não paga de novo sem o operador pedir.
    with pytest.raises(servico.Impedido, match="Nada mudou"):
        await servico.comecar_analise(s, claude, "fulano")
    assert (await servico.estimar(s, claude))["nada_mudou"] is True

    # Decisões: a rejeitada vai com o motivo e não volta, mesmo se o Claude repetir.
    with pytest.raises(ValueError, match="motivo"):
        await servico.decidir(s, por_acao["inativar"].id, "rejeitar", "fulano")
    await servico.decidir(s, por_acao["inativar"].id, "rejeitar", "fulano", "Vamos usar doces")
    await servico.decidir(s, por_acao["criar"].id, "aceitar", "fulano")
    rodada = await analisar(s, fabrica, claude)
    assert "inativar MERCEARIA › DOCES | Vamos usar doces" in rodada.enviado
    assert "criar MERCEARIA › OLEOS" in rodada.enviado
    por_acao = await sugestoes_por_acao(s)
    assert por_acao["inativar"].situacao == "rejeitada" and por_acao["criar"].situacao == "aceita"

    # A equipe criou a categoria na tela do Consinco: a leitura seguinte fecha a sugestão.
    fake_consinco.categorias.append(cat(1400, "OLEOS", 945, 2, "S"))
    rodada = await ler(s, fabrica, sessao_consinco, vf)
    assert "1 sugestão(ões) já feita(s)" in rodada.mensagem
    assert (await sugestoes_por_acao(s))["criar"].situacao == "feita"
    assert fake_consinco.escritas == []


async def test_aberta_que_nao_volta_fica_como_antiga_e_erro_mantem_tudo(fake_consinco, fake_vf, sessao_consinco, vf, fabrica,
                                                                        s, claude, fake_claude):
    preencher(fake_consinco, fake_vf)
    await catalogo(s)
    await ler(s, fabrica, sessao_consinco, vf)
    fake_claude.corpo = {"resumo": "", "sugestoes": [s_ia("renomear", categoria_id=951, nome="CHOCOLATE")]}
    await analisar(s, fabrica, claude)
    fake_claude.erro = (500, "x")
    rodada = await analisar(s, fabrica, claude, repetir=True)
    assert rodada.situacao == "erro" and (await sugestoes_por_acao(s))["renomear"].situacao == "aberta"
    fake_claude.erro, fake_claude.corpo = None, {"resumo": "", "sugestoes": []}
    await analisar(s, fabrica, claude, repetir=True)
    assert (await sugestoes_por_acao(s))["renomear"].situacao == "antiga"


# --- tela ---

def test_tela_da_arvore(vf, consinco, database_url, fake_consinco, fake_vf, claude, fake_claude):
    preencher(fake_consinco, fake_vf)
    fake_claude.corpo = {"resumo": "Resumo na tela.", "sugestoes": [s_ia("renomear", categoria_id=951, nome="CHOCOLATE")]}

    def esperar(cliente):
        for _ in range(100):
            r = cliente.get("/arvore/situacao").json()
            if r["situacao"] != "andamento":
                return r
            time.sleep(0.05)
        raise AssertionError("não terminou")

    with TestClient(criar_app(vf=vf, consinco=consinco, database_url=database_url, claude=claude)) as cliente:
        assert cliente.get("/arvore", follow_redirects=False).status_code == 303  # sem login
        cliente.post("/entrar", data={"usuario": "fulano", "senha": "certa", "volta": "/"})
        assert "ainda não foi lida" in cliente.get("/arvore").text
        assert "não foi lida" in cliente.post("/arvore/estimar").json()["erro"]
        cliente.post("/arvore/ler")
        assert esperar(cliente)["situacao"] == "pronto"
        assert "Listagem" in cliente.post("/arvore/estimar").json()["erro"]  # sem famílias ainda
        cliente.post("/listagem/sincronizar")
        for _ in range(100):
            if cliente.get("/listagem/situacao").json()["situacao"] != "andamento":
                break
            time.sleep(0.05)
        e = cliente.post("/arvore/estimar").json()
        assert e["tokens"] == 50_000 and e["minimo"] == pytest.approx(0.2) and e["maximo"] == pytest.approx(1.48)
        cliente.post("/arvore/analisar")
        assert esperar(cliente)["situacao"] == "pronto"
        assert "Resumo na tela." in cliente.get("/arvore").text
        d = cliente.get("/arvore/dados").json()
        assert {c["id"] for c in d["categorias"]} == {945, 950, 951, 960}
        x = d["sugestoes"][0]
        assert (x["antes"], x["depois"]) == ("MERCEARIA › DOCES › CHOCOLATES", "MERCEARIA › DOCES › CHOCOLATE")
        r = cliente.post(f"/arvore/sugestoes/{x['id']}", data={"acao": "aceitar"})
        assert r.json()["sugestao"]["situacao"] == "aceita"
        assert cliente.post("/arvore/sugestoes/999", data={"acao": "aceitar"}).status_code == 409
    assert fake_consinco.escritas == []


# --- classificação das famílias ---

def indicar(*indicacoes):
    """[(família, categoria, confiança, motivo)] no formato da resposta."""
    return {"classificacoes": [dict(zip(("familia_id", "categoria_id", "confianca", "motivo"), i)) for i in indicacoes]}


async def preparar_classificacao(s, fake_consinco, fake_vf, sessao_consinco, vf, fabrica, extras=0):
    preencher(fake_consinco, fake_vf)
    fake_consinco.categorias += [cat(970, "OLEOS", 945, 2, "S"), cat(1, " A CLASSIFICAR", status="F"),
                                 cat(2, "FAMILIAS", 1, 2, "S", status="F"), cat(961, "CANETAS", 960, 2, "S")]
    fake_consinco.familia_categorias.append(vinculo(70, 2))
    await catalogo(s)
    s.add(m.CatalogoFamilia(id_familia=70, nome="PILHA AA", ncm="85061000"))
    s.add_all(m.CatalogoFamilia(id_familia=1000 + i, nome=f"PRODUTO {i}") for i in range(extras))
    await s.commit()
    await ler(s, fabrica, sessao_consinco, vf)


async def classificar(s, fabrica, claude, limite=None):
    rodada, pedido = await cl.comecar(s, claude, "fulano", limite)
    await cl.classificar(rodada.id, pedido, claude, fabrica)
    await s.refresh(rodada)
    return rodada


async def classes(s):
    s.expire_all()
    return {(x.id_familia, x.id_categoria): x.situacao for x in (await s.scalars(select(m.ArvoreClassificacao))).all()}


async def test_classifica_so_o_que_falta_e_confere_a_resposta(fake_consinco, fake_vf, sessao_consinco, vf, fabrica, s, claude,
                                                              fake_claude):
    await preparar_classificacao(s, fake_consinco, fake_vf, sessao_consinco, vf, fabrica)
    fake_claude.corpo = indicar((55, 970, "alta", ""), (55, 951, "baixa", "repetida"), (70, None, "baixa", "Falta PILHAS"),
                                (46, 970, "alta", "já classificada"), (999, 970, "alta", "não existe"))
    rodada = await classificar(s, fabrica, claude)

    assert rodada.situacao == "pronto" and rodada.mensagem == "1 família(s) com categoria indicada e 1 em que nenhuma serve."
    assert await classes(s) == {(55, 970): "aberta", (70, None): "sem_opcao"}
    pedido = json.loads(fake_claude.pedidos[-1].content)
    fixo, texto = pedido["system"][1], pedido["messages"][0]["content"]
    assert fixo["cache_control"] == {"type": "ephemeral"}
    assert "MERCEARIA › DOCES\n  951 CHOCOLATES" in fixo["text"] and "970 OLEOS" in fixo["text"]
    assert "CANETAS" not in fixo["text"] and "FAMILIAS" not in fixo["text"]  # ramo inativo; do próprio Consinco
    assert "CHOCOLATE NESTLE PRESTIGIO 33G | 951" in fixo["text"]  # exemplo: já classificada pela equipe
    assert "55 | OLEO DE SOJA | 15079011" in texto and "PRESTIGIO" not in texto
    with pytest.raises(servico.Impedido, match="já têm uma indicação"):
        await cl.montar_pedido(s, claude)

    # Categoria nova na árvore: a que não tinha opção volta a ser perguntada; a aberta, não.
    fake_consinco.categorias.append(cat(980, "PILHAS", 945, 2, "S"))
    await ler(s, fabrica, sessao_consinco, vf)
    assert [f.id for f in (await cl.montar_pedido(s, claude)).familias] == [70]
    assert fake_consinco.escritas == []


async def test_decisoes_da_equipe(fake_consinco, fake_vf, sessao_consinco, vf, fabrica, s, claude, fake_claude):
    await preparar_classificacao(s, fake_consinco, fake_vf, sessao_consinco, vf, fabrica)
    fake_claude.corpo = indicar((55, 951, "baixa", "Dúvida"), (70, 951, "baixa", ""))
    await classificar(s, fabrica, claude)
    ids = {x.id_familia: x.id for x in (await s.scalars(select(m.ArvoreClassificacao))).all()}

    with pytest.raises(ValueError, match="motivo"):
        await cl.decidir(s, [ids[55]], "rejeitar", "fulano")
    with pytest.raises(ValueError, match="da lista"):
        await cl.trocar(s, ids[55], 945, "fulano")  # não aceita família
    await cl.trocar(s, ids[55], 970, "fulano")
    assert await classes(s) == {(55, 951): "rejeitada", (55, 970): "aceita", (70, 951): "aberta"}
    with pytest.raises(ValueError, match="outra indicação"):
        await cl.decidir(s, [ids[55]], "reabrir", "fulano")
    assert len(await cl.decidir(s, [ids[55], ids[70]], "aceitar", "fulano")) == 1  # a rejeitada não é aceita em grupo

    # Rejeitada: a família é perguntada de novo, com o motivo, e a mesma categoria não volta.
    await cl.decidir(s, [ids[70]], "rejeitar", "fulano", "Pilha não é doce")
    pedido = await cl.montar_pedido(s, claude)
    assert [f.id for f in pedido.familias] == [70]
    assert "MERCEARIA › DOCES › CHOCOLATES (Pilha não é doce)" in pedido.texto(pedido.familias)
    assert "OLEO DE SOJA | 970 | MERCEARIA › OLEOS" in pedido.fixo  # a decisão vira exemplo
    fake_claude.corpo = indicar((70, 951, "alta", ""))
    rodada = await classificar(s, fabrica, claude)
    assert "1 sem resposta que sirva" in rodada.mensagem and (await classes(s))[(70, 951)] == "rejeitada"

    # A equipe classificou no Consinco: uma como combinado, a outra em outra categoria.
    fake_claude.corpo = indicar((70, 970, "media", ""))
    await classificar(s, fabrica, claude)
    fake_consinco.familia_categorias += [vinculo(55, 970), vinculo(70, 951)]
    rodada = await ler(s, fabrica, sessao_consinco, vf)
    assert "1 classificação(ões) aceita(s) já feita(s)" in rodada.mensagem
    assert await classes(s) == {(55, 951): "rejeitada", (55, 970): "feita", (70, 951): "rejeitada", (70, 970): "substituida"}
    assert fake_consinco.escritas == []


async def test_lotes_custo_e_falha_no_meio(fake_consinco, fake_vf, sessao_consinco, vf, fabrica, s, claude, fake_claude,
                                           monkeypatch):
    monkeypatch.setattr(cl, "FAMILIAS_POR_LOTE", 10)
    await preparar_classificacao(s, fake_consinco, fake_vf, sessao_consinco, vf, fabrica, extras=28)  # 30 sem categoria
    fake_claude.corpo = lambda req: indicar(*(
        (int(linha.split(" | ")[0]), 970, "alta", "") for linha in json.loads(req.content)["messages"][0]["content"].splitlines()
        if linha.split(" | ")[0].isdigit()))

    e = await cl.estimar(s, claude)
    assert (e["familias"], e["lotes"], e["previsto"]) == (30, 3, None) and e["minimo"] < e["maximo"]
    rodada = await classificar(s, fabrica, claude, limite=5)
    assert rodada.dados["respondidas"] == 5 and rodada.custo == pytest.approx(0.40)
    e = await cl.estimar(s, claude)
    assert e["familias"] == 25 and e["previsto"] is not None

    fake_claude.falhar_apos = len(fake_claude.pedidos) + 1  # o primeiro lote passa, os outros não
    rodada = await classificar(s, fabrica, claude)
    assert rodada.situacao == "erro" and "10 família(s) com categoria indicada; as outras ficaram" in rodada.mensagem
    assert rodada.custo == pytest.approx(0.40)  # só o lote que respondeu
    fake_claude.falhar_apos = None
    rodada = await classificar(s, fabrica, claude)
    assert rodada.situacao == "pronto" and rodada.dados["respondidas"] == 15
    assert len(await classes(s)) == 30


async def test_resposta_que_nao_serviu_tambem_entra_no_custo(fake_consinco, fake_vf, sessao_consinco, vf, fabrica, s, claude,
                                                             fake_claude):
    await preparar_classificacao(s, fake_consinco, fake_vf, sessao_consinco, vf, fabrica)
    fake_claude.stop_reason = "max_tokens"
    rodada = await classificar(s, fabrica, claude)
    assert rodada.situacao == "erro" and rodada.custo == pytest.approx(0.40) and await classes(s) == {}


def test_custo_com_cache():
    # US$ 4 por milhão: 1 milhão gravado no cache custa 5; lido, 0,20.
    assert custo("claude-opus-5-5", 0, 0, cache_gravado=1_000_000) == pytest.approx(5)
    assert custo("claude-opus-5-5", 0, 0, cache_lido=1_000_000) == pytest.approx(0.20)


def test_tela_de_classificar(vf, consinco, database_url, fake_consinco, fake_vf, claude, fake_claude):
    preencher(fake_consinco, fake_vf)
    fake_consinco.categorias.append(cat(970, "OLEOS", 945, 2, "S"))
    fake_claude.corpo = indicar((55, 951, "media", "Dúvida"))

    def esperar(cliente, rota):
        for _ in range(100):
            if (r := cliente.get(rota).json())["situacao"] != "andamento":
                return r
            time.sleep(0.05)
        raise AssertionError("não terminou")

    with TestClient(criar_app(vf=vf, consinco=consinco, database_url=database_url, claude=claude)) as cliente:
        cliente.post("/entrar", data={"usuario": "fulano", "senha": "certa", "volta": "/"})
        assert "ainda não foi lida" in cliente.get("/arvore/familias").text
        cliente.post("/arvore/ler")
        esperar(cliente, "/arvore/situacao")
        cliente.post("/listagem/sincronizar")
        esperar(cliente, "/listagem/situacao")
        assert "Classificar famílias (1 sem categoria)" in cliente.get("/arvore").text
        assert cliente.post("/arvore/familias/estimar", data={"limite": "50"}).json()["familias"] == 1
        cliente.post("/arvore/familias/classificar", data={"limite": "50"})
        assert esperar(cliente, "/arvore/situacao")["situacao"] == "pronto"
        assert "0 ainda sem indicação" in cliente.get("/arvore/familias").text
        d = cliente.get("/arvore/familias/dados").json()
        assert d["linhas"][0]["caminho"] == "MERCEARIA › DOCES › CHOCOLATES"
        assert {c["id"] for c in d["categorias"]} == {951, 970}
        x = d["linhas"][0]["id"]
        assert cliente.post("/arvore/familias/decidir", data={"ids": str(x), "acao": "rejeitar"}).status_code == 409
        r = cliente.post(f"/arvore/familias/{x}/trocar", data={"categoria": "970"}).json()
        assert {(li["categoria"], li["situacao"]) for li in r["linhas"]} == {(951, "rejeitada"), (970, "aceita")}
    assert fake_consinco.escritas == []


async def test_historico_guarda_instrucoes_e_cache(fake_consinco, fake_vf, sessao_consinco, vf, fabrica, s, claude, fake_claude):
    await preparar_classificacao(s, fake_consinco, fake_vf, sessao_consinco, vf, fabrica)
    fake_claude.corpo = indicar((55, 970, "alta", ""), (70, 970, "alta", ""))
    rodada = await classificar(s, fabrica, claude)
    assert rodada.instrucoes == cl.SISTEMA and rodada.chamadas == 1
    assert (rodada.tokens_cache_gravado, rodada.tokens_cache_lido) == (0, 0)
    assert [r.id for r in await servico.historico(s)] == [rodada.id]  # a leitura da árvore não entra


def test_tela_do_historico(vf, consinco, database_url, fake_consinco, fake_vf, claude):
    preencher(fake_consinco, fake_vf)
    with TestClient(criar_app(vf=vf, consinco=consinco, database_url=database_url, claude=claude)) as cliente:
        assert cliente.get("/arvore/claude", follow_redirects=False).status_code == 303  # precisa entrar
        cliente.post("/entrar", data={"usuario": "fulano", "senha": "certa", "volta": "/"})
        assert "Nada foi pedido ao Claude ainda" in cliente.get("/arvore/claude").text

        async def gravar():
            async with cliente.app.state.fabrica() as s:
                s.add_all([
                    m.ArvoreRodada(tipo="leitura", iniciado_por="fulano", situacao="pronto"),
                    m.ArvoreRodada(tipo="analise", iniciado_por="fulano", situacao="pronto", modelo="claude-opus-5-5",
                                   mensagem="2 sugestão(ões)", enviado="<familias>\n1 | PÃO", tokens_entrada=194774,
                                   tokens_saida=49606, custo=1.771, dados={"resumo": "Falta PADARIA à árvore"},
                                   concluido_em=m.agora()),
                    m.ArvoreRodada(tipo="familias", iniciado_por="beltrano", etapa="Classificando", enviado="x")])
                await s.commit()
        cliente.portal.call(gravar)

        lista = cliente.get("/arvore/claude").text
        assert "194.774" in lista and "US$ 1,77" in lista and "Classificando…" in lista
        assert "/arvore/claude/2" in lista and "/arvore/claude/1\"" not in lista
        envio = cliente.get("/arvore/claude/2").text
        assert "&lt;familias&gt;\n1 | PÃO" in envio and "Falta PADARIA à árvore" in envio
        assert "este envio é anterior a esta tela" in envio
        assert "Ainda não chegou" in cliente.get("/arvore/claude/3").text
        assert "não existe" in cliente.get("/arvore/claude/1").text  # a leitura não é envio ao Claude
        assert "não existe" in cliente.get("/arvore/claude/99").text
