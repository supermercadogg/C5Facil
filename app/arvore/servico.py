"""Árvore mercadológica (docs/arvore-mercadologica.md): a cópia da árvore do Consinco e as sugestões do Claude.

Tarefas em segundo plano, uma de cada vez (`arvore_rodada`; a classificação das famílias é outra, em classificacao.py):
- ler: lê as categorias e os vínculos das famílias no Consinco e os grupos no Varejo Fácil, e troca a cópia de uma vez;
- analisar: manda a cópia ao Claude, confere a resposta e guarda as sugestões para a equipe decidir.
Só leitura no Consinco e no Varejo Fácil: a equipe faz o que aceitar na tela do Consinco."""

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import defer

from app import models as m
from app.arvore import sugestoes as sug
from app.conectores.consinco import SessaoConsinco
from app.conectores.erros import ErroConector
from app.conectores.varejofacil import VarejoFacil
from app.ia.claude import MAX_TOKENS, Claude, ErroIA, Uso, custo
from app.models import agora
from app.parametros import carregar

log = logging.getLogger(__name__)

LEITURA, ANALISE, FAMILIAS = "leitura", "analise", "familias"  # FAMILIAS: app/arvore/classificacao.py
ANDAMENTO, PRONTO, ERRO = "andamento", "pronto", "erro"
ACOES = {"aceitar": m.SUGESTAO_ACEITA, "rejeitar": m.SUGESTAO_REJEITADA, "reabrir": m.SUGESTAO_ABERTA}
ROTULOS_ACAO = {"criar": "Criar", "renomear": "Renomear", "mover": "Mover", "juntar": "Juntar", "inativar": "Inativar"}
ROTULOS_PRIORIDADE = {"alta": "Alta", "media": "Média", "baixa": "Baixa"}
_trava = asyncio.Lock()  # entre conferir que não há rodada e criar a nova


class Impedido(Exception):
    """O pedido não pode ser feito agora; a mensagem é para o operador."""

    def __init__(self, mensagem: str):
        super().__init__(mensagem)
        self.mensagem = mensagem


async def ultima(s: AsyncSession, tipo: str | None = None, situacao: str | None = None) -> m.ArvoreRodada | None:
    consulta = select(m.ArvoreRodada).order_by(m.ArvoreRodada.id.desc()).limit(1)
    if tipo:
        consulta = consulta.where(m.ArvoreRodada.tipo == tipo)
    if situacao:
        consulta = consulta.where(m.ArvoreRodada.situacao == situacao)
    return await s.scalar(consulta)


async def marcar_interrompidas(s: AsyncSession) -> None:
    """Ao subir: o que estava em andamento parou com o aplicativo."""
    await s.execute(update(m.ArvoreRodada).where(m.ArvoreRodada.situacao == ANDAMENTO).values(
        situacao=ERRO, concluido_em=agora(), etapa="",
        mensagem="O C5Facil foi reiniciado no meio desta tarefa. Comece de novo."))
    await s.commit()


async def comecar(s: AsyncSession, tipo: str, usuario: str, **campos) -> m.ArvoreRodada:
    async with _trava:
        if await ultima(s, situacao=ANDAMENTO):
            raise Impedido("Já há uma leitura ou análise da árvore em andamento. Espere ela terminar.")
        rodada = m.ArvoreRodada(tipo=tipo, iniciado_por=usuario, etapa="Começando", **campos)
        s.add(rodada)
        await s.commit()
        return rodada


async def etapa(fabrica, rodada_id: int, texto: str) -> None:
    async with fabrica() as s:
        await s.execute(update(m.ArvoreRodada).where(m.ArvoreRodada.id == rodada_id).values(etapa=texto))
        await s.commit()


async def encerrar_com_erro(fabrica, rodada_id: int, mensagem: str) -> None:
    async with fabrica() as s:
        await s.execute(update(m.ArvoreRodada).where(m.ArvoreRodada.id == rodada_id).values(
            situacao=ERRO, etapa="", mensagem=mensagem, concluido_em=agora()))
        await s.commit()


# --- Leitura da árvore no Consinco ---

def _inteiro(valor) -> int | None:
    try:
        return int(valor) if valor is not None else None
    except (TypeError, ValueError):
        return None


def categoria_de_cada_familia(vinculos: list[dict], categorias: dict[int, m.CatalogoCategoria]) -> dict[int, int]:
    """{família: categoria}. A família tem um vínculo em cada nível do caminho, inclusive os inativos e os das outras
    árvores: vale o ativo mais fundo desta árvore."""
    escolhida: dict[int, tuple] = {}
    for v in vinculos:
        familia, c = _inteiro(v.get("idFamilia")), categorias.get(_inteiro(v.get("idCategoria")))
        if familia is None or c is None or v.get("status") != "A" or c.status == "I":
            continue
        peso = (c.nivel, c.id_categoria)
        if familia not in escolhida or peso > escolhida[familia]:
            escolhida[familia] = peso
    return {familia: peso[1] for familia, peso in escolhida.items()}


async def ler(rodada_id: int, consinco: SessaoConsinco, vf: VarejoFacil, fabrica: async_sessionmaker[AsyncSession]) -> None:
    from app.arvore import classificacao  # ele usa este módulo

    def andamento(texto: str):
        async def ao_ler(total: int) -> None:
            await etapa(fabrica, rodada_id, f"{texto}: {total}")
        return ao_ler

    try:
        async with fabrica() as s:
            params = await carregar(s)
        divisao, tipo = int(params["divisao_padrao"]), str(params["arvore_tipo"]).strip().upper()
        lidas = await consinco.categorias(divisao, tipo, ao_ler=andamento("Lendo as categorias do Consinco"))
        if not lidas:
            raise Impedido(f"O Consinco não devolveu nenhuma categoria do tipo {tipo} na divisão {divisao}. Confira os "
                           "parâmetros arvore_tipo e divisao_padrao nas Configurações.")
        categorias = {int(c["idCategoria"]): m.CatalogoCategoria(
            id_categoria=int(c["idCategoria"]), id_pai=_inteiro(c.get("idCategoriaPai")),
            nivel=_inteiro(c.get("nivelHierarquia")) or 1, nome=str(c.get("descricao") or "").strip()[:100],
            aceita_familia=c.get("aceitaFamilia") == "S", status=str(c.get("status") or "")[:5]) for c in lidas}
        vinculos = await consinco.familias_das_categorias(divisao, ao_ler=andamento("Lendo as famílias das categorias"))
        por_familia = categoria_de_cada_familia(vinculos, categorias)

        await etapa(fabrica, rodada_id, "Lendo as seções e os grupos do Varejo Fácil")
        aviso = ""
        try:
            grupos = await vf.arvore_mercadologica()
        except ErroConector as e:  # só ajuda a análise: a árvore do Consinco vale sem ela
            log.warning("árvore: Varejo Fácil: %s", e.mensagem)
            async with fabrica() as s:
                anterior = await ultima(s, LEITURA, PRONTO)
            grupos = ((anterior.dados if anterior else None) or {}).get("varejo_facil") or []
            aviso = f" Os grupos do Varejo Fácil não foram lidos: {e.mensagem}"

        async with fabrica() as s:
            await s.execute(delete(m.CatalogoFamiliaCategoria))
            await s.execute(delete(m.CatalogoCategoria))
            s.add_all(categorias.values())
            s.add_all(m.CatalogoFamiliaCategoria(id_familia=f, id_categoria=c) for f, c in por_familia.items())
            await s.flush()
            feitas = await _fechar_feitas(s)
            classificadas = await classificacao.fechar(s)
            rodada = await s.get(m.ArvoreRodada, rodada_id)
            rodada.dados = {"varejo_facil": grupos}
            rodada.situacao, rodada.etapa, rodada.concluido_em = PRONTO, "", agora()
            rodada.mensagem = (f"{len(categorias)} categoria(s) e {len(por_familia)} família(s) classificada(s)."
                               + (f" {feitas} sugestão(ões) já feita(s) no Consinco." if feitas else "")
                               + (f" {classificadas} classificação(ões) aceita(s) já feita(s) no Consinco." if classificadas
                                  else "") + aviso)
            await s.commit()
    except (ErroConector, Impedido) as e:
        await encerrar_com_erro(fabrica, rodada_id, f"{e.mensagem} A árvore continua a da leitura anterior.")
    except Exception:
        log.exception("leitura da árvore mercadológica")
        await encerrar_com_erro(fabrica, rodada_id, "A leitura parou por um erro inesperado do C5Facil. A árvore continua "
                                 "a da leitura anterior. Tente de novo; se repetir, avise o suporte.")


async def _fechar_feitas(s: AsyncSession) -> int:
    arvore = await arvore_da_copia(s)
    n = 0
    for x in (await s.scalars(select(m.ArvoreSugestao).where(
            m.ArvoreSugestao.situacao.in_((m.SUGESTAO_ABERTA, m.SUGESTAO_ACEITA))))).all():
        if sug.feita(x, arvore):
            x.situacao = m.SUGESTAO_FEITA
            n += 1
    return n


# --- Dados da análise ---

async def arvore_da_copia(s: AsyncSession) -> sug.Arvore:
    return sug.Arvore([sug.Categoria(id=c.id_categoria, pai=c.id_pai, nome=c.nome, aceita_familia=c.aceita_familia,
                                     ativa=c.status != "I", do_sistema=c.status not in ("A", "I"))
                       for c in (await s.scalars(select(m.CatalogoCategoria))).all()])


async def _grupos_vf_das_familias(s: AsyncSession) -> dict[int, str]:
    """Grupo do Varejo Fácil de cada família, pelos produtos lidos lá na importação (o código I é o id do VF). Nem toda
    leitura guardou a seção: a família sem ela vai sem grupo."""
    detalhes = m.Proposta.dados_fonte["detalhes"]
    lidos = await s.execute(
        select(m.Proposta.chave_fonte, detalhes["secaoId"].as_string(), detalhes["grupoId"].as_string(),
               detalhes["subgrupoId"].as_string())
        .where(detalhes["secaoId"].as_string().is_not(None)).order_by(m.Proposta.id))
    do_produto = {chave: ".".join(str(x) for x in partes if x) for chave, *partes in lidos.all()}
    contagem: dict[int, dict[str, int]] = {}
    for p in (await s.scalars(select(m.CatalogoProduto).order_by(m.CatalogoProduto.id_produto))).all():
        for c in p.codigos or []:
            grupo = do_produto.get(str(c.get("codigo") or "").lstrip("0")) if c.get("tipo") == "I" else None
            if grupo:
                da_familia = contagem.setdefault(p.id_familia, {})
                da_familia[grupo] = da_familia.get(grupo, 0) + 1
    return {f: max(sorted(grupos), key=grupos.get) for f, grupos in contagem.items()}


async def familias_da_copia(s: AsyncSession, com_grupo_vf: bool = False) -> list[sug.Familia]:
    categoria = dict((await s.execute(select(m.CatalogoFamiliaCategoria.id_familia,
                                             m.CatalogoFamiliaCategoria.id_categoria))).all())
    grupos = await _grupos_vf_das_familias(s) if com_grupo_vf else {}
    return [sug.Familia(id=f.id_familia, nome=f.nome or "", ncm=f.ncm or "", categoria=categoria.get(f.id_familia),
                        grupo_vf=grupos.get(f.id_familia, ""))
            for f in (await s.scalars(select(m.CatalogoFamilia).order_by(m.CatalogoFamilia.id_familia))).all()]


def _em_uma_linha(x: m.ArvoreSugestao) -> str:
    if x.acao == "criar":
        return f"criar {x.depois}"
    if x.acao == "inativar":
        return f"inativar {x.antes}"
    return f"{x.acao} {x.antes} → {x.depois}"


@dataclass
class Pedido:
    modelo: str
    texto: str
    impressao: str
    arvore: sug.Arvore
    familias: list[sug.Familia]


async def exigir_ia(s: AsyncSession, claude: Claude) -> tuple[dict, m.ArvoreRodada]:
    """O que toda análise precisa: Claude ligado e com chave, e a árvore lida. Devolve (parâmetros, última leitura)."""
    params = await carregar(s)
    if str(params.get("ia_ligada") or "").strip().upper() != "S":
        raise Impedido("O uso do Claude está desligado (parâmetro ia_ligada nas Configurações).")
    if not claude.disponivel:
        raise Impedido("O Claude não está configurado: falta ANTHROPIC_API_KEY no .env do servidor.")
    leitura = await ultima(s, LEITURA, PRONTO)
    if leitura is None:
        raise Impedido("A árvore ainda não foi lida: clique em “Ler a árvore do Consinco” primeiro.")
    return params, leitura


async def familias_para_analise(s: AsyncSession) -> list[sug.Familia]:
    familias = await familias_da_copia(s, com_grupo_vf=True)
    if not familias:
        raise Impedido("A Listagem de produtos e famílias está vazia: sincronize com o Consinco primeiro.")
    return familias


async def montar_pedido(s: AsyncSession, claude: Claude) -> Pedido:
    params, leitura = await exigir_ia(s, claude)
    familias = await familias_para_analise(s)
    arvore = await arvore_da_copia(s)
    decididas = (await s.scalars(select(m.ArvoreSugestao).where(
        m.ArvoreSugestao.situacao.in_((m.SUGESTAO_REJEITADA, m.SUGESTAO_ACEITA))).order_by(m.ArvoreSugestao.id))).all()
    texto = sug.montar_texto(
        arvore, familias, (leitura.dados or {}).get("varejo_facil") or [], str(params.get("arvore_orientacao") or ""),
        [(_em_uma_linha(x), x.motivo_decisao) for x in decididas if x.situacao == m.SUGESTAO_REJEITADA],
        [_em_uma_linha(x) for x in decididas if x.situacao == m.SUGESTAO_ACEITA])
    modelo = str(params.get("ia_modelo") or "").strip()
    impressao = hashlib.sha256("\n".join((modelo, sug.SISTEMA, texto)).encode()).hexdigest()
    return Pedido(modelo, texto, impressao, arvore, familias)


async def _nada_mudou(s: AsyncSession, impressao: str) -> bool:
    anterior = await ultima(s, ANALISE, PRONTO)
    return anterior is not None and anterior.impressao == impressao


async def estimar(s: AsyncSession, claude: Claude) -> dict:
    """Tamanho e custo do pedido, antes de mandar. A contagem não custa nada."""
    pedido = await montar_pedido(s, claude)
    tokens = await claude.contar(pedido.modelo, sug.SISTEMA, pedido.texto, sug.RespostaArvore)
    return {"modelo": pedido.modelo, "familias": len(pedido.familias), "categorias": len(pedido.arvore.por_id),
            "tokens": tokens, "minimo": custo(pedido.modelo, tokens, 0),
            "maximo": custo(pedido.modelo, tokens, MAX_TOKENS), "nada_mudou": await _nada_mudou(s, pedido.impressao)}


# --- Análise pelo Claude ---

async def comecar_analise(s: AsyncSession, claude: Claude, usuario: str, *, repetir: bool = False) -> tuple:
    pedido = await montar_pedido(s, claude)
    if not repetir and await _nada_mudou(s, pedido.impressao):
        raise Impedido("Nada mudou desde a última análise: a árvore, as famílias e as decisões são as mesmas.")
    rodada = await comecar(s, ANALISE, usuario, impressao=pedido.impressao, modelo=pedido.modelo, enviado=pedido.texto,
                           instrucoes=sug.SISTEMA)
    return rodada, pedido


async def analisar(rodada_id: int, pedido: Pedido, claude: Claude, fabrica: async_sessionmaker[AsyncSession]) -> None:
    ultimo_aviso = time.monotonic()

    async def ao_escrever(letras: int) -> None:
        nonlocal ultimo_aviso
        if time.monotonic() - ultimo_aviso >= 2:
            ultimo_aviso = time.monotonic()
            await etapa(fabrica, rodada_id, f"O Claude está escrevendo as sugestões ({letras} letras)")

    try:
        await etapa(fabrica, rodada_id, "O Claude está analisando a árvore. Pode levar alguns minutos")
        r = await claude.perguntar(pedido.modelo, sug.SISTEMA, pedido.texto, sug.RespostaArvore, ao_escrever)
        async with fabrica() as s:
            rodada = await s.get(m.ArvoreRodada, rodada_id)
            rodada.dados, rodada.resumo = r.conteudo.model_dump(), r.conteudo.resumo.strip()
            somar_uso(rodada, r.uso, pedido.modelo)
            await s.commit()  # o que foi pago fica registrado, mesmo que a conferência falhe
            validas, descartadas = sug.conferir(r.conteudo, pedido.arvore, pedido.familias)
            for d in descartadas:
                log.info("árvore: sugestão descartada na rodada %s: %s", rodada_id, d)
            novas, rejeitadas = await _guardar(s, rodada_id, validas)
            rodada.situacao, rodada.etapa, rodada.concluido_em = PRONTO, "", agora()
            rodada.mensagem = (f"{len(validas) - rejeitadas} sugestão(ões), {novas} nova(s)."
                               + (f" {len(descartadas)} descartada(s) pelo C5Facil por não servir(em) para a árvore."
                                  if descartadas else ""))
            await s.commit()
    except ErroIA as e:
        if e.uso:
            async with fabrica() as s:
                somar_uso(await s.get(m.ArvoreRodada, rodada_id), e.uso, pedido.modelo)
                await s.commit()
        await encerrar_com_erro(fabrica, rodada_id, f"{e.mensagem} As sugestões continuam as da análise anterior.")
    except Exception:
        log.exception("análise da árvore mercadológica")
        await encerrar_com_erro(fabrica, rodada_id, "A análise parou por um erro inesperado do C5Facil. As sugestões "
                                 "continuam as da análise anterior. Tente de novo; se repetir, avise o suporte.")


def somar_uso(rodada: m.ArvoreRodada, uso: Uso, pedido: str) -> None:
    """Acrescenta à rodada o que uma chamada gastou."""
    rodada.modelo = uso.modelo
    rodada.tokens_entrada = (rodada.tokens_entrada or 0) + uso.tokens_entrada
    rodada.tokens_saida = (rodada.tokens_saida or 0) + uso.saida
    rodada.tokens_cache_gravado = (rodada.tokens_cache_gravado or 0) + uso.cache_gravado
    rodada.tokens_cache_lido = (rodada.tokens_cache_lido or 0) + uso.cache_lido
    rodada.chamadas = (rodada.chamadas or 0) + 1
    valor = uso.custo(pedido)
    if valor is not None:
        rodada.custo = (rodada.custo or 0.0) + valor


async def _guardar(s: AsyncSession, rodada_id: int, validas: list[sug.Sugestao]) -> tuple[int, int]:
    """Junta as sugestões da rodada às que já existem. Devolve (novas, repetidas de rejeitadas)."""
    existentes = {x.chave: x for x in (await s.scalars(select(m.ArvoreSugestao))).all()}
    novas = rejeitadas = 0
    for ordem, v in enumerate(validas, start=1):
        x = existentes.pop(v.chave, None)
        if x is not None and x.situacao == m.SUGESTAO_REJEITADA:
            rejeitadas += 1
            continue  # não volta
        if x is None:
            x = m.ArvoreSugestao(chave=v.chave, acao=v.acao, categoria_id=v.categoria_id, nome=v.nome, pai_id=v.pai_id,
                                 pais_novos=v.pais_novos or None, destino_id=v.destino_id, situacao=m.SUGESTAO_ABERTA)
            s.add(x)
            novas += 1
        elif x.situacao != m.SUGESTAO_ACEITA:
            x.situacao = m.SUGESTAO_ABERTA
        x.rodada_id, x.ordem, x.aceita_familia, x.familias = rodada_id, ordem, v.aceita_familia, v.familias or None
        x.prioridade, x.motivo, x.alerta, x.antes, x.depois = v.prioridade, v.motivo, v.alerta, v.antes, v.depois
    for x in existentes.values():
        if x.situacao == m.SUGESTAO_ABERTA:
            x.situacao = m.SUGESTAO_ANTIGA
    return novas, rejeitadas


async def decidir(s: AsyncSession, sugestao_id: int, acao: str, usuario: str, motivo: str = "") -> m.ArvoreSugestao:
    """Aceitar (fazer na tela do Consinco), rejeitar (com o motivo) ou reabrir. Só no C5Facil."""
    x = await s.get(m.ArvoreSugestao, sugestao_id)
    if x is None:
        raise ValueError("Esta sugestão não existe mais. Recarregue a página.")
    if acao not in ACOES:
        raise ValueError("Ação desconhecida.")
    if x.situacao == m.SUGESTAO_FEITA:
        raise ValueError("Esta sugestão já foi feita no Consinco e não precisa de decisão.")
    if acao == "rejeitar" and not motivo.strip():
        raise ValueError("Diga por que a sugestão não serve: o motivo ajuda a próxima análise.")
    x.situacao = ACOES[acao]
    x.decidido_por, x.decidido_em = (usuario, agora()) if acao != "reabrir" else (None, None)
    x.motivo_decisao = motivo.strip() if acao == "rejeitar" else ""
    await s.commit()
    return x


# --- Tela ---

def linha_sugestao(x: m.ArvoreSugestao) -> dict:
    decidido = m.no_fuso_local(x.decidido_em).strftime("%d/%m/%Y %H:%M") if x.decidido_em else ""
    return {"id": x.id, "acao": x.acao, "acao_nome": ROTULOS_ACAO.get(x.acao, x.acao), "categoria_id": x.categoria_id,
            "nome": x.nome, "pai_id": x.pai_id, "pais_novos": x.pais_novos or [], "destino_id": x.destino_id,
            "aceita_familia": x.aceita_familia, "familias": x.familias or [], "prioridade": x.prioridade,
            "prioridade_nome": ROTULOS_PRIORIDADE.get(x.prioridade, x.prioridade), "motivo": x.motivo,
            "alerta": x.alerta, "antes": x.antes, "depois": x.depois, "situacao": x.situacao,
            "situacao_nome": m.ROTULOS_SUGESTAO.get(x.situacao, x.situacao),
            "decidido": " ".join(p for p in (x.decidido_por or "", decidido) if p), "motivo_decisao": x.motivo_decisao}


async def dados(s: AsyncSession) -> dict:
    arvore = await arvore_da_copia(s)
    sugestoes = (await s.scalars(select(m.ArvoreSugestao).order_by(m.ArvoreSugestao.rodada_id.desc(),
                                                                   m.ArvoreSugestao.ordem))).all()
    return {
        "categorias": [{"id": c.id, "pai": c.pai if c.pai in arvore.por_id else None, "nome": c.nome,
                        "aceita": c.aceita_familia, "ativa": c.ativa, "sistema": arvore.protegida(c.id)} for c in arvore.em_ordem()],
        "familias": [{"id": f.id, "nome": f.nome, "categoria": f.categoria} for f in await familias_da_copia(s)],
        "sugestoes": [linha_sugestao(x) for x in sugestoes],
    }


async def historico(s: AsyncSession, limite: int = 200) -> list[m.ArvoreRodada]:
    """O que foi pedido ao Claude, do mais novo para o mais antigo, sem os textos (são grandes)."""
    return list((await s.scalars(
        select(m.ArvoreRodada).where(m.ArvoreRodada.tipo.in_((ANALISE, FAMILIAS)))
        .options(defer(m.ArvoreRodada.enviado), defer(m.ArvoreRodada.instrucoes), defer(m.ArvoreRodada.dados),
                 defer(m.ArvoreRodada.resumo))
        .order_by(m.ArvoreRodada.id.desc()).limit(limite))).all())


async def custo_total(s: AsyncSession) -> float:
    return await s.scalar(select(func.sum(m.ArvoreRodada.custo))) or 0.0
