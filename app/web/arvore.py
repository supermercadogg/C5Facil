"""Árvore mercadológica: a árvore de categorias do Consinco (cópia) e as sugestões do Claude, com aceitar, rejeitar e
reabrir. Nada daqui grava no Consinco: a equipe faz na tela de lá, e a leitura seguinte fecha a sugestão."""

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app import db
from app import models as m
from app.arvore import servico
from app.conectores.consinco import Credencial
from app.ia.claude import ErroIA
from app.parametros import carregar
from app.web.base import avisar, consinco_de, em_segundo_plano, operador, tela

rotas = APIRouter(prefix="/arvore")


def _voltar() -> RedirectResponse:
    return RedirectResponse("/arvore", status_code=303)


@rotas.get("")
async def inicio(request: Request, _=Depends(operador), s: AsyncSession = Depends(db.sessao)):
    params = await carregar(s)
    ligada = str(params.get("ia_ligada") or "").strip().upper() == "S"
    return tela(request, "arvore/inicio.html", leitura=await servico.ultima(s, servico.LEITURA, servico.PRONTO),
                analise=await servico.ultima(s, servico.ANALISE, servico.PRONTO), rodada=await servico.ultima(s),
                custo_total=await servico.custo_total(s), ia_ligada=ligada, ia_chave=request.app.state.claude.disponivel,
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
