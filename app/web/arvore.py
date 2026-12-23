"""Árvore mercadológica: a árvore de categorias do Consinco (cópia) e as sugestões do Claude, com aceitar, rejeitar e
reabrir. Nada daqui grava no Consinco: a equipe faz na tela de lá, e a leitura seguinte fecha a sugestão."""

import json

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app import db
from app import models as m
from app.arvore import classificacao, servico
from app.conectores.consinco import Credencial
from app.ia.claude import ErroIA
from app.parametros import carregar
from app.web.base import avisar, consinco_de, em_segundo_plano, operador, tela

rotas = APIRouter(prefix="/arvore")


def _voltar(destino: str = "/arvore") -> RedirectResponse:
    return RedirectResponse(destino, status_code=303)


async def _ia(request: Request, s: AsyncSession) -> dict:
    params = await carregar(s)
    return {"ia_ligada": str(params.get("ia_ligada") or "").strip().upper() == "S",
            "ia_chave": request.app.state.claude.disponivel}


def _limite(texto: str) -> int | None:
    return int(texto) if texto.strip().isdigit() and int(texto) > 0 else None


@rotas.get("")
async def inicio(request: Request, _=Depends(operador), s: AsyncSession = Depends(db.sessao)):
    return tela(request, "arvore/inicio.html", leitura=await servico.ultima(s, servico.LEITURA, servico.PRONTO),
                analise=await servico.ultima(s, servico.ANALISE, servico.PRONTO), rodada=await servico.ultima(s),
                custo_total=await servico.custo_total(s), **await _ia(request, s), familias=await classificacao.resumo(s),
                situacoes=list(m.ROTULOS_SUGESTAO.items()))


@rotas.get("/dados")
async def dados(_=Depends(operador), s: AsyncSession = Depends(db.sessao)):
    return JSONResponse(await servico.dados(s))


@rotas.get("/situacao")
async def situacao(_=Depends(operador), s: AsyncSession = Depends(db.sessao)):
    r = await servico.ultima(s)
    return JSONResponse({"situacao": r.situacao, "etapa": r.etapa, "mensagem": r.mensagem} if r else {"situacao": None})


@rotas.post("/ler")
async def ler(request: Request, cred: Credencial = Depends(operador), s: AsyncSession = Depends(db.sessao)):
    estado = request.app.state
    try:
        rodada = await servico.comecar(s, servico.LEITURA, cred.usuario)
    except servico.Impedido as e:
        avisar(request, e.mensagem, "erro")
        return _voltar()
    em_segundo_plano(request, servico.ler(rodada.id, consinco_de(request, cred), estado.vf, estado.fabrica))
    return _voltar()


@rotas.post("/estimar")
async def estimar(request: Request, _=Depends(operador), s: AsyncSession = Depends(db.sessao)):
    """Quanto a análise vai custar, antes de o operador confirmar."""
    try:
        return JSONResponse(await servico.estimar(s, request.app.state.claude))
    except (servico.Impedido, ErroIA) as e:
        return JSONResponse({"erro": e.mensagem}, status_code=409)


@rotas.post("/analisar")
async def analisar(request: Request, repetir: str = Form(""), cred: Credencial = Depends(operador),
                   s: AsyncSession = Depends(db.sessao)):
    estado = request.app.state
    try:
        rodada, pedido = await servico.comecar_analise(s, estado.claude, cred.usuario, repetir=repetir == "S")
    except servico.Impedido as e:
        avisar(request, e.mensagem, "erro")
        return _voltar()
    em_segundo_plano(request, servico.analisar(rodada.id, pedido, estado.claude, estado.fabrica))
    return _voltar()


@rotas.post("/sugestoes/{sugestao_id}")
async def decidir(sugestao_id: int, acao: str = Form(...), motivo: str = Form(""),
                  cred: Credencial = Depends(operador), s: AsyncSession = Depends(db.sessao)):
    try:
        x = await servico.decidir(s, sugestao_id, acao, cred.usuario, motivo)
    except ValueError as e:
        return JSONResponse({"erro": str(e)}, status_code=409)
    return JSONResponse({"sugestao": servico.linha_sugestao(x)})


# --- Histórico do Claude ---

TIPOS_CLAUDE = {servico.ANALISE: "Análise da árvore", servico.FAMILIAS: "Classificação de famílias"}


@rotas.get("/claude")
async def historico(request: Request, _=Depends(operador), s: AsyncSession = Depends(db.sessao)):
    return tela(request, "arvore/historico.html", rodadas=await servico.historico(s), TIPOS=TIPOS_CLAUDE,
                custo_total=await servico.custo_total(s), familias=await classificacao.resumo(s))


@rotas.get("/claude/{rodada_id}")
async def historico_envio(request: Request, rodada_id: int, _=Depends(operador), s: AsyncSession = Depends(db.sessao)):
    rodada = await s.get(m.ArvoreRodada, rodada_id)
    if rodada is None or rodada.tipo not in TIPOS_CLAUDE:
        avisar(request, "Esse envio ao Claude não existe.", "erro")
        return _voltar("/arvore/claude")
    resposta = json.dumps(rodada.dados, ensure_ascii=False, indent=2) if rodada.dados else ""
    return tela(request, "arvore/envio.html", r=rodada, tipo=TIPOS_CLAUDE[rodada.tipo], resposta=resposta)


# --- Classificação das famílias ---

@rotas.get("/familias")
async def familias(request: Request, _=Depends(operador), s: AsyncSession = Depends(db.sessao)):
    return tela(request, "arvore/familias.html", rodada=await servico.ultima(s),
                leitura=await servico.ultima(s, servico.LEITURA, servico.PRONTO),
                analise=await servico.ultima(s, servico.FAMILIAS), familias=await classificacao.resumo(s),
                custo_total=await servico.custo_total(s), **await _ia(request, s),
                situacoes=list(m.ROTULOS_CLASSE.items()))


@rotas.get("/familias/dados")
async def familias_dados(_=Depends(operador), s: AsyncSession = Depends(db.sessao)):
    return JSONResponse(await classificacao.dados(s))


@rotas.post("/familias/estimar")
async def familias_estimar(request: Request, limite: str = Form(""), _=Depends(operador),
                           s: AsyncSession = Depends(db.sessao)):
    try:
        return JSONResponse(await classificacao.estimar(s, request.app.state.claude, _limite(limite)))
    except (servico.Impedido, ErroIA) as e:
        return JSONResponse({"erro": e.mensagem}, status_code=409)


@rotas.post("/familias/classificar")
async def familias_classificar(request: Request, limite: str = Form(""), cred: Credencial = Depends(operador),
                               s: AsyncSession = Depends(db.sessao)):
    estado = request.app.state
    try:
        rodada, pedido = await classificacao.comecar(s, estado.claude, cred.usuario, _limite(limite))
    except servico.Impedido as e:
        avisar(request, e.mensagem, "erro")
        return _voltar("/arvore/familias")
    em_segundo_plano(request, classificacao.classificar(rodada.id, pedido, estado.claude, estado.fabrica))
    return _voltar("/arvore/familias")


@rotas.post("/familias/decidir")
async def familias_decidir(ids: str = Form(...), acao: str = Form(...), motivo: str = Form(""),
                           cred: Credencial = Depends(operador), s: AsyncSession = Depends(db.sessao)):
    """`ids` separados por vírgula: um campo só, porque o formulário tem limite de campos."""
    try:
        decididas = await classificacao.decidir(s, [int(i) for i in ids.split(",") if i.strip().isdigit()], acao,
                                                cred.usuario, motivo)
    except ValueError as e:
        return JSONResponse({"erro": str(e)}, status_code=409)
    return JSONResponse({"decididas": len(decididas)} | await classificacao.dados(s))


@rotas.post("/familias/{classificacao_id}/trocar")
async def familias_trocar(classificacao_id: int, categoria: int = Form(...), cred: Credencial = Depends(operador),
                          s: AsyncSession = Depends(db.sessao)):
    try:
        await classificacao.trocar(s, classificacao_id, categoria, cred.usuario)
    except ValueError as e:
        return JSONResponse({"erro": str(e)}, status_code=409)
    return JSONResponse(await classificacao.dados(s))
