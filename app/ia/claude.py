"""Ligação com o Claude (Anthropic), atrás de uma interface pequena: instruções + dados → resposta validada.

A IA é um complemento: sem chave, desligada ou com erro, o resto do C5Facil funciona igual. Quem chama trata só
`ErroIA`, que já traz a mensagem para o operador."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import anthropic
import httpx2
from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)

MAX_TOKENS = 64_000  # pensamento + resposta; também é o teto do custo de saída
RESERVA_BETA = "server-side-fallback-2026-07-01"


@dataclass(frozen=True)
class Modelo:
    entrada: float  # US$ por milhão de tokens
    saida: float
    cache: float  # US$ por milhão de tokens lidos do cache
    reserva: bool = True  # se a API troca de modelo sozinha quando este recusa o pedido (fallbacks)


# Preços da API da Anthropic em 12/2026. Modelo fora da lista funciona, mas sem custo estimado.
MODELOS = {
    "claude-opus-5-6": Modelo(4, 20, 0.20), "claude-opus-5-5": Modelo(4, 20, 0.20),
    "claude-sonnet-5-6": Modelo(2, 10, 0.10), "claude-sonnet-5-5": Modelo(2, 10, 0.10),
    "claude-haiku-5-5": Modelo(0.10, 0.50, 0.01, reserva=False),
}
GRAVAR_CACHE = 1.25  # gravar no cache (5 minutos) custa 25% a mais que a entrada comum
HAIKU_LONGO = 100_000  # acima disso, o Haiku 5.5 custa 5 vezes mais


def custo(modelo: str, entrada: int, saida: int, *, cache_gravado: int = 0, cache_lido: int = 0) -> float | None:
    """Custo estimado em dólares; None para um modelo sem preço conhecido. `entrada` é só o que ficou fora do cache."""
    preco = MODELOS.get(modelo)
    if preco is None:
        return None
    vezes = 5 if modelo == "claude-haiku-5-5" and entrada + cache_gravado + cache_lido > HAIKU_LONGO else 1
    return vezes * ((entrada + cache_gravado * GRAVAR_CACHE) * preco.entrada + cache_lido * preco.cache
                    + saida * preco.saida) / 1_000_000


@dataclass
class Uso:
    """O que uma chamada gastou."""

    modelo: str
    entrada: int  # fora do cache
    saida: int
    cache_gravado: int = 0
    cache_lido: int = 0

    @property
    def tokens_entrada(self) -> int:
        return self.entrada + self.cache_gravado + self.cache_lido

    def custo(self, pedido: str) -> float | None:
        """`pedido` = modelo pedido, para o caso de a API responder com um nome fora da tabela."""
        return custo(self.modelo if self.modelo in MODELOS else pedido, self.entrada, self.saida,
                     cache_gravado=self.cache_gravado, cache_lido=self.cache_lido)


class ErroIA(Exception):
    """`uso` vem quando a resposta chegou, foi cobrada e não serviu."""

    def __init__(self, mensagem: str, uso: Uso | None = None):
        super().__init__(mensagem)
        self.mensagem, self.uso = mensagem, uso


@dataclass
class Resposta:
    conteudo: BaseModel
    uso: Uso


def _traduzir(e: Exception) -> ErroIA:
    """Do erro mais específico para o mais geral."""
    if isinstance(e, anthropic.AuthenticationError):
        return ErroIA("O Claude recusou a chave de acesso. Confira ANTHROPIC_API_KEY no .env do servidor.")
    if isinstance(e, anthropic.PermissionDeniedError):
        return ErroIA("A chave do Claude não tem permissão para este uso. Confira a conta da Anthropic.")
    if isinstance(e, anthropic.NotFoundError):
        return ErroIA("O modelo do Claude não existe. Confira o parâmetro ia_modelo nas Configurações.")
    if isinstance(e, anthropic.RateLimitError):
        return ErroIA("O Claude está com pedidos demais agora. Espere alguns minutos e tente de novo.")
    if isinstance(e, anthropic.BadRequestError):
        if "credit balance" in str(e).lower():
            return ErroIA("A conta da Anthropic está sem créditos. Compre créditos no Console e tente de novo.")
        return ErroIA(f"O Claude não aceitou o pedido: {e.message}. Avise o suporte.")
    if isinstance(e, anthropic.APIStatusError):
        return ErroIA(f"O Claude está com problema (erro {e.status_code}). Tente de novo em alguns minutos.")
    return ErroIA("Não foi possível conectar ao Claude. Verifique a internet do servidor e tente de novo.")


class Claude:
    def __init__(self, api_key: str = "", *, http_client=None, max_retries: int = 2):
        self._cliente = (anthropic.AsyncAnthropic(api_key=api_key, http_client=http_client, max_retries=max_retries)
                         if api_key else None)

    @property
    def disponivel(self) -> bool:
        return self._cliente is not None

    async def fechar(self) -> None:
        if self._cliente:
            await self._cliente.close()

    @staticmethod
    def _pedido(modelo: str, sistema: str, texto: str, formato: type[BaseModel], fixo: str, esforco: str) -> dict:
        esquema = anthropic.transform_schema(formato)
        # A parte igual em várias chamadas seguidas fica em cache: da segunda em diante, sai muito mais barata.
        blocos = ([{"type": "text", "text": sistema}, {"type": "text", "text": fixo, "cache_control": {"type": "ephemeral"}}]
                  if fixo else sistema)
        return {"model": modelo, "system": blocos, "messages": [{"role": "user", "content": texto}],
                "output_config": {"effort": esforco, "format": {"type": "json_schema", "schema": esquema}}}

    def _exigir(self):
        if self._cliente is None:
            raise ErroIA("O Claude não está configurado: falta ANTHROPIC_API_KEY no .env do servidor.")
        return self._cliente

    async def contar(self, modelo: str, sistema: str, texto: str, formato: type[BaseModel], *, fixo: str = "",
                     esforco: str = "high") -> int:
        """Tokens de entrada do pedido. A contagem é gratuita."""
        cliente = self._exigir()
        try:
            r = await cliente.messages.count_tokens(**self._pedido(modelo, sistema, texto, formato, fixo, esforco))
        except anthropic.APIError as e:
            raise _traduzir(e) from e
        return r.input_tokens

    async def perguntar(self, modelo: str, sistema: str, texto: str, formato: type[BaseModel],
                        ao_escrever: Callable[[int], Awaitable[None]] | None = None, *, fixo: str = "",
                        esforco: str = "high", max_tokens: int = MAX_TOKENS) -> Resposta:
        """Uma pergunta, uma resposta no formato pedido. `ao_escrever(letras)` mostra o andamento da resposta; `fixo` é
        a parte dos dados que se repete nas próximas chamadas."""
        cliente = self._exigir()
        # Se o modelo recusar o pedido por segurança, a API tenta outro modelo na mesma chamada.
        conhecido = MODELOS.get(modelo)
        reserva = {"betas": [RESERVA_BETA], "fallbacks": "default"} if conhecido and conhecido.reserva else {}
        letras = 0
        try:
            async with cliente.beta.messages.stream(max_tokens=max_tokens, **reserva,
                                                    **self._pedido(modelo, sistema, texto, formato, fixo, esforco)) as fluxo:
                async for pedaco in fluxo.text_stream:
                    letras += len(pedaco)
                    if ao_escrever:
                        await ao_escrever(letras)
                r = await fluxo.get_final_message()
        except (anthropic.APIError, httpx2.HTTPError) as e:  # a queda no meio da resposta vem do httpx2
            log.warning("Claude: %r", e)
            raise _traduzir(e) from e
        uso = Uso(r.model, r.usage.input_tokens, r.usage.output_tokens, r.usage.cache_creation_input_tokens or 0,
                  r.usage.cache_read_input_tokens or 0)
        if r.stop_reason == "refusal":
            raise ErroIA("O Claude se recusou a responder a este pedido. Tente de novo; se repetir, avise o suporte.", uso)
        if r.stop_reason == "max_tokens":
            raise ErroIA("A resposta do Claude passou do tamanho máximo e foi cortada. Tente de novo; se repetir, avise "
                         "o suporte.", uso)
        texto_final = next((b.text for b in reversed(r.content) if b.type == "text"), "")
        try:
            if r.stop_reason != "end_turn":
                raise ValueError(f"stop_reason={r.stop_reason}")
            conteudo = formato.model_validate_json(texto_final)
        except (ValidationError, ValueError) as e:
            log.warning("Claude: resposta fora do formato (%s, pedido %s): %s", r.stop_reason, getattr(r, "_request_id", None), e)
            raise ErroIA("O Claude respondeu fora do formato esperado. Tente de novo.", uso) from e
        return Resposta(conteudo=conteudo, uso=uso)
