"""Natureza da receita da família nova (EFD-Contribuições, tabelas 4.3.10 a 4.3.17).

No Consinco, cada natureza é um item de uma tabela auxiliar de PIS/COFINS (GET /api/v1/Tributacao/tabela-pis-cofins).
A família guarda o código do item em codNatRec (como número: "004" vira 4) e o idItem em seqNatRec. O mesmo código
aparece em mais de uma tabela; quem diz a tabela é o CST de saída do PIS/COFINS. O produto do VF traz só o código
(naturezaDeImpostoFederalId, apesar do nome), e a proposta procura o item de mesmo código nas tabelas do CST.
Testes de 02/12/2026 em docs/testes-postman (família 281: código 918, idItem 530, tabela 4.3.13, CST 06).

Código genérico do VF (29/12/2026): os produtos de perfumaria e os medicamentos vêm com a natureza 2, e a 4.3.10 do
Consinco tem o item "002", mas a tela de lá não salva a família com ele. O parâmetro natureza_troca diz por qual código
trocar, pelo NCM (2 vira 202 na perfumaria e 201 no medicamento). Código que tem troca nunca é gravado como veio.
"""

import re

from app.conectores.consinco import SessaoConsinco
from app.conectores.erros import ErroConector, SessaoExpirada

# Tabela do SPED (campo `codigo` da tabela no Consinco) -> CSTs de saída que usam a tabela. É o layout da
# EFD-Contribuições, não decisão de negócio; a descrição de cada tabela no Consinco diz o mesmo.
CSTS_DA_TABELA = {
    "4.3.10": ("02", "04"),  # monofásica, alíquotas diferenciadas
    "4.3.11": ("03", "04"),  # monofásica, alíquotas por unidade de medida
    "4.3.12": ("05",),  # substituição tributária
    "4.3.13": ("06",),  # alíquota zero
    "4.3.14": ("07",),  # isenção
    "4.3.15": ("08",),  # sem incidência
    "4.3.16": ("09",),  # suspensão
    "4.3.17": ("02",),  # outros produtos com alíquotas diferenciadas
}
CSTS_DA_TROCA = CSTS_DA_TABELA["4.3.10"]  # os códigos genéricos que o parâmetro natureza_troca troca são da 4.3.10
_REGRA = re.compile(r"\s*(\d{1,3})\s*=\s*(\d{1,3})\s*:\s*(\d{2,8}(?:[\s,]+\d{2,8})*)[\s,]*")
DESCRICAO_MAX = 110  # caracteres da descrição na lista da tela (a do SPED chega a 500)


def numero(codigo) -> int | None:
    """O código como número: o VF tem 4 e o Consinco, "004"."""
    try:
        return int(str(codigo).strip())
    except (TypeError, ValueError):
        return None


def cst_de_saida(campos: dict) -> str:
    """O CST de saída que escolhe a tabela: o do PIS; sem ele, o da COFINS (normalmente são iguais)."""
    return str(campos.get("cst_pis_saida") or "").strip() or str(campos.get("cst_cofins_saida") or "").strip()


def usa_natureza(cst: str) -> bool:
    return any(cst in csts for csts in CSTS_DA_TABELA.values())


def tabelas_do_cst(tabelas: list[dict], cst: str) -> list[dict]:
    """As tabelas do Consinco (com os itens) que valem para o CST, na ordem do SPED."""
    por_codigo = {str(t.get("codigo") or "").strip(): t for t in tabelas}
    return [por_codigo[c] for c, csts in CSTS_DA_TABELA.items() if cst in csts and c in por_codigo]


def regras_de_troca(texto: str | None) -> list[tuple[int, int, str]]:
    """O parâmetro natureza_troca ("2=202: 3303 3305; 2=201: 3004") em (código do VF, código no Consinco, começo do
    NCM). ValueError com a parte que não dá para entender."""
    regras = []
    for parte in str(texto or "").split(";"):
        if not parte.strip():
            continue
        achado = _REGRA.fullmatch(parte)
        if not achado:
            raise ValueError(parte.strip())
        de, para, ncms = achado.groups()
        regras += [(int(de), int(para), ncm) for ncm in re.split(r"[\s,]+", ncms)]
    return regras


def _regras(params: dict | None) -> list[tuple[int, int, str]]:
    try:
        return regras_de_troca((params or {}).get("natureza_troca"))
    except ValueError as e:  # a tela de Configurações não deixa salvar assim; só mexendo direto no banco
        raise ErroConector(f"O parâmetro natureza_troca está errado em Configurações: {e}") from e


def tem_troca(codigo, cst: str, regras: list[tuple[int, int, str]]) -> bool:
    return cst in CSTS_DA_TROCA and any(de == numero(codigo) for de, _, _ in regras)


def trocar(codigo_vf: str, ncm: str, cst: str, regras: list[tuple[int, int, str]]) -> str:
    """O código do VF depois da troca pelo NCM (o começo mais longo decide). Vazio se o código tem troca, mas não para
    este NCM: o operador escolhe. Sem troca, o próprio código."""
    if not tem_troca(codigo_vf, cst, regras):
        return codigo_vf
    ncm = re.sub(r"\D", "", str(ncm or ""))
    achadas = [(len(comeco), para) for de, para, comeco in regras if de == numero(codigo_vf) and ncm.startswith(comeco)]
    return str(max(achadas)[1]) if achadas else ""


def _itens(tabela: dict) -> list[dict]:
    return tabela.get("tabelaAuxiliarPCItens") or []


def com_codigo(tabelas: list[dict], codigo) -> list[tuple[dict, dict]]:
    """(tabela, item) de cada item com este código."""
    alvo = numero(codigo)
    return [(t, i) for t in tabelas for i in _itens(t) if alvo is not None and numero(i.get("codigo")) == alvo]


def por_id(tabelas: list[dict], id_item) -> tuple[dict, dict] | None:
    alvo = numero(id_item)
    return next(((t, i) for t in tabelas for i in _itens(t) if alvo is not None and numero(i.get("idItem")) == alvo),
                None)


def proposta_do_vf(tabelas: list[dict], codigo_vf: str) -> str:
    """O idItem do código do VF nas tabelas do CST. Vazio se nenhum item ou mais de um tem esse código (no CST 04, os
    códigos 101 a 113 estão nas duas tabelas): o operador escolhe."""
    achados = com_codigo(tabelas, codigo_vf)
    return str(achados[0][1]["idItem"]) if len(achados) == 1 else ""


def _curta(texto: str) -> str:
    texto = " ".join(str(texto or "").split())
    return texto if len(texto) <= DESCRICAO_MAX else texto[:DESCRICAO_MAX - 1].rstrip() + "…"


def opcoes(tabelas: list[dict]) -> list[dict]:
    """A lista da tela: uma por tabela, com os itens em ordem de código."""
    return [{
        "codigo": str(t.get("codigo") or ""),
        "descricao": _curta(t.get("descricao")),
        "itens": [{"id": str(i.get("idItem")), "codigo": str(i.get("codigo") or "").strip(),
                   "descricao": _curta(i.get("descricao")), "completa": " ".join(str(i.get("descricao") or "").split())}
                  for i in sorted(_itens(t), key=lambda i: (numero(i.get("codigo")) is None, numero(i.get("codigo")) or 0))
                  if i.get("idItem") is not None],
    } for t in tabelas]


def _erro_generico(codigo) -> str:
    return (f"O Consinco não salva a família com a natureza {codigo}, que é genérica. Escolha na lista a do tipo do "
            "produto (ex.: 202 = perfumaria e higiene; 201 = medicamentos).")


def aviso(tabelas: list[dict], cst: str, escolhido: str, codigo_vf: str, vf_lido: bool, ncm: str = "",
          regras: list[tuple[int, int, str]] = ()) -> str | None:
    """O que a tela diz ao lado da lista, ou None se está tudo certo."""
    if tem_troca(codigo_vf, cst, regras):
        trocado = trocar(codigo_vf, ncm, cst, regras)
        if not trocado and not escolhido:
            return (f"No Varejo Fácil a natureza é a {codigo_vf}, genérica, e não há troca para o NCM {ncm or '(vazio)'} em "
                    "Configurações (natureza_troca). Escolha na lista a do tipo do produto.")
        achado = por_id(tabelas, escolhido) if escolhido else None
        if achado and tem_troca(achado[1].get("codigo"), cst, regras):
            return _erro_generico(achado[1].get("codigo"))
        if achado and trocado and numero(trocado) != numero(achado[1].get("codigo")):
            return f"Para o NCM {ncm}, a natureza combinada em Configurações é a {trocado}."
        if achado:
            return None
        codigo_vf = trocado or codigo_vf
    if escolhido:
        achado = por_id(tabelas, escolhido)
        if achado is None:
            return f"A natureza escolhida não é das tabelas do CST de saída {cst}. Escolha de novo na lista."
        if codigo_vf and numero(codigo_vf) != numero(achado[1].get("codigo")):
            return f"Diferente do Varejo Fácil, que tem a natureza {codigo_vf}."
        return None
    if not vf_lido:
        return ("A natureza do Varejo Fácil não foi lida nesta proposta (preparada antes de 02/12/2026). "
                f"Escolha na lista: o CST de saída {cst} pede uma.")
    if not codigo_vf:
        return f"O Varejo Fácil não tem natureza da receita neste produto. Escolha na lista: o CST de saída {cst} pede uma."
    achados = com_codigo(tabelas, codigo_vf)
    if not achados:
        return (f"A natureza {codigo_vf} do Varejo Fácil não está nas tabelas do CST de saída {cst} no Consinco. "
                "Confira o CST e escolha a natureza na lista.")
    if len(achados) > 1:
        return (f"A natureza {codigo_vf} do Varejo Fácil está em mais de uma tabela do CST de saída {cst} "
                f"({' e '.join(str(t.get('codigo')) for t, _ in achados)}). Escolha qual na lista.")
    return f"Escolha a natureza na lista: o CST de saída {cst} pede uma (no Varejo Fácil é a {codigo_vf})."


async def proposta(consinco: SessaoConsinco, campos: dict, codigo_vf: str, params: dict | None = None) -> str:
    """O idItem que a proposta traz preenchido (vazio se o CST não usa natureza ou o código não decide sozinho)."""
    cst = cst_de_saida(campos)
    if not codigo_vf or not usa_natureza(cst):
        return ""
    try:
        codigo = trocar(codigo_vf, campos.get("ncm", ""), cst, _regras(params))
        return proposta_do_vf(tabelas_do_cst(await consinco.tabelas_pis_cofins(), cst), codigo) if codigo else ""
    except SessaoExpirada:
        raise
    except ErroConector:
        return ""  # a tela diz o que houve (para_tela)


async def para_tela(consinco: SessaoConsinco, campos: dict, dados_fonte: dict | None, params: dict | None = None) -> dict:
    """{"cst", "tabelas" (a lista, vazia se não há o que escolher), "aviso", "mensagem" (quando não há lista)}."""
    cst = cst_de_saida(campos)
    tela = {"cst": cst, "tabelas": [], "aviso": None, "mensagem": ""}
    if not usa_natureza(cst):
        tela["mensagem"] = (f"o CST de saída {cst} não usa; não vai." if cst
                            else "sem CST de saída de PIS/COFINS, não vai.")
        return tela
    try:
        regras = _regras(params)
        do_cst = tabelas_do_cst(await consinco.tabelas_pis_cofins(), cst)
    except SessaoExpirada:
        raise
    except ErroConector as e:
        tela["mensagem"] = f"não foi possível ler as naturezas no Consinco ({e.mensagem}). Atualize a página."
        return tela
    if not do_cst:
        tabelas = ", ".join(c for c, csts in CSTS_DA_TABELA.items() if cst in csts)
        tela["mensagem"] = f"o Consinco não tem a tabela {tabelas} do CST de saída {cst}; não vai."
        return tela
    dados = dados_fonte or {}
    tela["tabelas"] = opcoes(do_cst)
    tela["aviso"] = aviso(do_cst, cst, str(campos.get("natureza_receita") or "").strip(),
                          str(dados.get("natureza_receita") or ""), "natureza_receita" in dados,
                          str(campos.get("ncm") or "").strip(), regras)
    return tela


async def aprovada(consinco: SessaoConsinco, campos: dict, params: dict | None = None, *,
                   obrigatoria: bool) -> tuple[dict | None, str | None]:
    """A natureza aprovada, conferida no Consinco (leitura nova, sem a cópia da tela). Devolve ({"valor" (código, como
    no Consinco), "id_item", "tabela"} ou None se não vai, erro para o operador ou None)."""
    cst = cst_de_saida(campos)
    escolhido = str(campos.get("natureza_receita") or "").strip()
    if not usa_natureza(cst):
        if escolhido:
            return None, (f"O CST de saída {cst or '(vazio)'} não usa natureza da receita. Deixe a natureza sem "
                          "escolha ou corrija o CST.")
        return None, None
    do_cst = tabelas_do_cst(await consinco.tabelas_pis_cofins(copia=False), cst)
    if not do_cst:
        return None, None  # o Consinco não tem a tabela: não há o que escolher (a tela avisa)
    if not escolhido:
        return None, (f"O CST de saída {cst} pede a natureza da receita. Escolha uma na lista." if obrigatoria else None)
    achado = por_id(do_cst, escolhido)
    if achado is None:
        return None, f"A natureza escolhida não é das tabelas do CST de saída {cst}. Escolha de novo na lista."
    tabela, item = achado
    if obrigatoria and tem_troca(item.get("codigo"), cst, _regras(params)):  # família que ainda vai ser criada
        return None, _erro_generico(str(item.get("codigo") or "").strip())
    return {"valor": str(item.get("codigo") or "").strip(), "id_item": item["idItem"],
            "tabela": str(tabela.get("codigo") or "")}, None
