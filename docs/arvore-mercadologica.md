# Árvore mercadológica

Página dedicada à árvore de categorias do Consinco (`/arvore`), com sugestões do Claude para criar categorias, dentro da
hierarquia, e ajustar as que existem. Implementada em 23/12/2026. Segue as decisões de
[analise-cadastral.md](analise-cadastral.md): só críticas e recomendações, IA liga/desliga, memória no banco do C5Facil.

**Primeira análise de verdade (23/12/2026):** 194.774 tokens enviados, 49.606 na resposta, cerca de US$ 1,77 e quase 7
minutos, com `claude-opus-5-5`. Vieram 59 sugestões: 57 categorias novas e a inativação de MERCEARIA e BAZAR, porque a
orientação pedia 3 níveis. O Claude não sabe que a migração está no meio (9.147 produtos pendentes na Lista de importação
nesse dia).

**Primeira leitura de verdade (23/12/2026):** 1.949 categorias (1.944 ativas, 1.414 aceitam família, todas estas no 5º
nível) e só 34 famílias classificadas, em 15 categorias.

## Como funciona

1. **Ler a árvore do Consinco**: lê as categorias da divisão (`divisao_padrao`) e do tipo (`arvore_tipo`, M = mercadológica),
   os vínculos das famílias e as seções, grupos e subgrupos do Varejo Fácil. A cópia é trocada de uma vez, só quando a
   leitura inteira deu certo. Se só o Varejo Fácil falhar, a árvore vale, com os grupos da leitura anterior.
2. **Analisar com o Claude**: mostra o tamanho do pedido e o custo mínimo e máximo, e só manda depois da confirmação.
3. **Decidir**: a equipe aceita (e faz na tela do Consinco), rejeita (com o motivo) ou reabre cada sugestão.
4. **Ler de novo**: a sugestão que já está como pedido na árvore fecha sozinha ("Feita no Consinco").

**Nada é gravado no Consinco.** O módulo não tem rota de escrita. `POST Categoria`, `PATCH Categoria`,
`POST Familia/categoria` e `POST Familia/{id}/ativar-categoria` existem na especificação e nunca foram testadas.

## Categoria de cada família

A família tem um vínculo em cada nível do caminho, inclusive inativos e de outras árvores (tipos C e L). Vale o vínculo
ativo mais fundo, em categoria que não está inativa. Nas famílias 46 e 61, os vínculos vão até o último nível (1358,
CHOCOLATE TABLETE, o 5º).

A tela do Consinco (Cadastros › Categorias, botão Mix) mostra a mesma árvore, com até 5 níveis: PERECIVEIS › ACOUGUE › AVES ›
AVES CONGELADAS › FRANGO INTEIRO. O primeiro item é "A CLASSIFICAR", do próprio Consinco, com as famílias que ninguém
classificou. Ela e a "FAMILIAS" de dentro vêm da API com `status` = `F`, que a especificação não explica. Por isso, só `I`
conta como inativa, e a categoria com outra situação além de `A` e `I` não recebe sugestão, nem as de dentro dela.

## O que vai ao Claude

- a orientação da equipe (parâmetro `arvore_orientacao`), escrita como está nas Configurações;
- cada categoria: número, nível, se aceita família, situação, quantas famílias tem e o caminho;
- cada família da cópia da Listagem: número, nome, NCM, categoria e o grupo no Varejo Fácil, quando conhecido (pelos
  produtos lidos na importação; em 23/12/2026, 470 das 1.020 famílias);
- os nomes das seções, grupos e subgrupos do Varejo Fácil;
- as sugestões rejeitadas, com o motivo, e as aceitas que ainda não foram feitas.

Não vão preços, custos, fornecedores nem dados de pessoas. As instruções fixas estão em `SISTEMA`
(`app/arvore/sugestoes.py`).

## Sugestões

| Ação | O que é |
|---|---|
| Criar | Categoria nova dentro de uma existente, do primeiro nível ou de outra sugerida na mesma análise |
| Renomear | Nome novo |
| Mover | Outra categoria de cima; leva junto o que está dentro |
| Juntar | Uma deixa de ser usada e as famílias passam para a outra |
| Inativar | Categoria que a loja não usa |

O C5Facil confere cada uma (`conferir`) e descarta a que não serve: nome com mais de 25 caracteres (limite do
Consinco), nome repetido no mesmo lugar, categoria que não existe ou está inativa, categoria dentro dela mesma, ou
sugestão que contradiz outra. A tela diz quantas foram descartadas; o motivo de cada uma fica no log. Os alertas (famílias a
reclassificar, categoria de cima que hoje aceita família) são calculados pelo C5Facil, não pelo Claude.

A chave da sugestão junta a ação e os alvos: a mesma sugestão numa análise nova mantém a decisão, e a rejeitada não
volta. A aberta que a análise seguinte não repete fica "De análise anterior".

## Classificar as famílias

Aba "Classificar famílias" (`/arvore/familias`, `app/arvore/classificacao.py`). Nasceu do que a primeira leitura mostrou: 1.414
categorias que aceitam família e 986 famílias sem nenhuma. O Claude indica, para cada uma, uma categoria **que já existe**.

- **Quais vão:** as famílias sem categoria, ou em "A CLASSIFICAR", que ainda não têm indicação. O operador escolhe quantas
  mandar (a tela propõe 50, para ver a qualidade antes) e vê o custo. Depois da primeira vez, a tela mostra também o custo
  previsto, pela média das anteriores.
- **O que vai:** nome, NCM, o nome do grupo no Varejo Fácil e as categorias já rejeitadas para ela, com o motivo. Como
  exemplo, as famílias já classificadas e as decisões da equipe.
- **Lotes** de 150 famílias. A lista de categorias é igual em todos e fica no cache do Claude: o primeiro lote vai sozinho e
  os outros, três de cada vez. Cada lote é guardado quando chega; numa falha, param os que faltam, e a próxima vez continua
  dali.
- **Resposta:** a categoria, a confiança (alta, média, baixa) e a dúvida, ou "nenhuma serve", com a categoria que faria falta.
  O C5Facil descarta categoria que não está na lista, família que não foi mandada e categoria já rejeitada para a família.
- **Decisões:** aceitar (uma ou as marcadas), trocar por outra categoria (a indicada fica rejeitada) ou rejeitar, com o motivo.
  A rejeitada volta a ser perguntada na próxima vez, sem repetir a categoria.
- **Não pergunta de novo** a família com indicação aberta ou aceita, enquanto o nome, o NCM e o grupo forem os mesmos. A que
  ficou em "nenhuma serve" volta quando as categorias da árvore mudam.
- **Nada é gravado no Consinco.** A equipe classifica na tela de lá, e a leitura seguinte da árvore fecha a indicação.

## Claude

- `app/ia/claude.py`: SDK oficial, atrás de uma interface pequena (instruções + dados + formato → resposta validada).
- Chave em `ANTHROPIC_API_KEY`, no `.env`. Parâmetros `ia_ligada` e `ia_modelo` (padrão `claude-opus-5-5`, como em
  [analise-cadastral.md](analise-cadastral.md#integração-com-o-claude)). O `claude-opus-5-6` custa o mesmo, mas exige que a
  conta aceite 30 dias de retenção dos dados na Anthropic.
- Se o modelo recusar o pedido por segurança, a API tenta outro modelo na mesma chamada (`fallbacks`).
- Nada mudou desde a última análise (hash do pedido): só manda de novo se o operador confirmar.
- Cada análise fica em `arvore_rodada`: o que foi enviado, as respostas, o modelo, os tokens e o custo estimado, inclusive o
  da resposta que chegou e não serviu. A aba "Histórico do Claude" (`/arvore/claude`) mostra tudo, inclusive as instruções
  fixas (guardadas desde 23/12/2026) e quanto veio do cache. A contagem de tokens antes do envio é gratuita e não entra.

## Tabelas

`catalogo_categoria` e `catalogo_familia_categoria` (cópia do Consinco, só para esta tela), `arvore_rodada` (leituras e
análises), `arvore_sugestao` e `arvore_classificacao` (uma linha por família e categoria já indicada).

## Ainda não

- Usar as famílias em "nenhuma serve" na análise da árvore, para sugerir as categorias que faltam.
- Gravar no Consinco o que foi aceito, com aprovação item a item: depende de testar as rotas de escrita no Postman.
