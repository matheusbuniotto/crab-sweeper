# Bug Sweeper que melhora sozinho

Status: plano. Nada aqui está construído ainda.

Objetivo: o Bug Sweeper revisa melhor a cada mês sem retreinar pesos de modelo. O que muda
é texto: as instruções do prompt e as regras de review (`REVIEW_RULES_PATH`). Toda mudança passa por um eval com
casos reais e vira um PR que o dono aprova.

## Resumo

1. Montar um eval set com PRs reais e gabarito (achados certos, falsos positivos, misses).
2. Montar um scorer offline: precisão, recall, gravidade e custo por review.
3. Corrigir as lacunas que o eval apontar (a primeira é o corte de diff em 24k).
4. Coletar feedback do GitHub para gerar casos novos. Um humano confirma cada caso.
5. Só então rodar o GEPA para evoluir prompt + regras. O candidato só vira PR se ganhar
   do atual no eval sem regressão.

## Onde estamos hoje

- `ai.py` monta `system_prompt(rules) = BASE_PROMPT + regras`. Uma chamada, sem tools.
- As regras não ficam neste repo: são config do deploy, lidas de `REVIEW_RULES_PATH` (arquivo
  ou pasta de `*.md`) na máquina que roda o bot. Abaixo, `review_rules.md` é esse conteúdo.
- O modelo padrão é `z-ai/glm-5.3-flash` (`config.py`), `temperature: 0.1`, saída JSON.
- O modelo vê título, body, checks determinísticos e o diff. Nada mais.
- O diff é cortado em `MAX_DIFF_CHARS = 24000`, na ordem da API do GitHub (alfabética).
- Não há busca no repositório. A permissão `Contents: Read` já existe, mas não é usada.
- As regras do deploy têm 6 seções, escritas à mão a partir de correções.
  `tests/test_review_rules.py` testa o carregamento com um fixture. Não mede efeito.
- Não há banco nem log de reviews. O comentário é editado no lugar a cada review.
- Webhooks tratados (`events.py`): `pull_request` (`opened`, `synchronize`,
  `ready_for_review`, `reopened`) e `issue_comment` `created` com a menção.

### O que o primeiro caso mostra

O primeiro caso real é um PR privado: um diff de ~86k caracteres em 35 arquivos. O corte
em 24k, em ordem alfabética, escondeu os arquivos de código, o schema novo e os arquivos
Terraform. O modelo viu docs, configs e um schema apagado. Não viu o resto.

| Erro | Tipo | Causa provável |
|---|---|---|
| "campo X não é validado" | falso positivo | a validação existe num arquivo de código que ficou depois do corte |
| "a saída virou texto livre" | falso positivo | o modelo viu o schema antigo apagado, mas não o schema novo em outro formato (também cortado) |
| recurso de infra destruído pelo apply | miss | drift entre state e código; os `.tf` ficaram depois do corte; só o body do PR citava |
| erro de índice num caminho de binário como P1 | gravidade alta demais | risco real, mas não bloqueante; P3 a confirmar pelo dono |

Os dois falsos positivos e o miss vêm do corte, não do prompt. Só um lockfile ocupava ~26k
caracteres. Lição: medir antes de otimizar texto. O GEPA não conserta um input cortado.

## 1. Eval set

Um caso = um PR real congelado num commit, com gabarito escrito por um humano.

### Onde fica

O `crab-sweeper` é público. Os PRs avaliados são, em geral, privados. Então:

- **Código do eval** (schema, loader, scorer, CLI) fica neste repo, em `evals/`.
- **Casos reais** ficam num repo privado. O loader acha eles por caminho
  (`--cases <dir>`) ou pela env var `CRABSWEEPER_EVALS_DIR`. Nunca entram neste repo.
- `evals/cases/` neste repo guarda só casos sintéticos ou de repos públicos, para testes
  e CI.
- `tests/test_docs_privacy.py` falha se `docs/` ou o `README.md` citarem nomes privados.

### Formato

```text
$CRABSWEEPER_EVALS_DIR/
  cases/
    <repo>-<pr>-<sha8>/
      case.yaml      # gabarito, escrito por humano
      input.json     # snapshot: PullRequest + checks, como o app viu
      context/       # (fase 2) arquivos fora do diff lidos no head
```

`input.json` é o `PullRequest` serializado (título, body, arquivos, patches). O eval roda
sem GitHub e o input não muda quando o PR muda.

`case.yaml`, com um exemplo fictício no mesmo molde do primeiro caso:

```yaml
id: example-org/example-service#123@0123abcd
repo: example-org/example-service
pr: 123
head_sha: 0123abcd...      # SHA completo do head revisado
added: 2026-12-06
source: correção humana no PR

expected:            # achados que o review deve trazer
  - id: infra-resource-destroyed
    priority: P1
    summary: o apply destrói um recurso que está no state e não no código
    match:
      files: ["infra/**"]
      keywords: ["destroy|destroyed|recreate", "state"]
    history: miss

  - id: index-error-overrated
    priority: P3     # foi dado como P1; gravidade a confirmar pelo dono
    summary: erro de índice já tratado; nota de robustez, não bloqueio
    match:
      keywords: ["IndexError"]
    history: overrated

false_positives:     # achados que o review NÃO pode trazer
  - id: field-not-validated
    summary: "campo não é validado"; a validação existe em outro arquivo
    match:
      keywords: ["validat"]
  - id: output-became-free-text
    summary: "saída virou texto livre"; o schema mudou de formato, não sumiu
    match:
      keywords: ["free text|free-text", "schema"]
```

Regras do formato:

- `expected` e `false_positives` são listas curtas. Um caso não precisa listar tudo.
- `match` é a parte determinística. O juiz decide quando o match é ambíguo.
- `history` diz de onde veio o item (`miss`, `overrated`, `confirmed`). Serve para relatório.

### Como cresce

- Toda correção humana num review vira um caso. É a mesma regra de hoje para
  `review_rules.md`, só que agora com teste de verdade.
- Um script (`scripts/add_case.py <repo> <pr>`) baixa o snapshot no head revisado e cria
  um `case.yaml` rascunho a partir do feedback coletado (seção 3). O dono edita e confirma.
- Meta: 10 casos antes da fase 4 (GEPA), 30 para rodar sem medo de overfit.
- Separar um **holdout** de ~30% dos casos. O GEPA nunca vê o holdout. O gate usa ele.
- Casos de PRs limpos (sem bug real) também entram. Medem o ruído: o ideal é zero P0/P1.

## 2. Métrica

Por caso, comparar os achados do review com o gabarito.

### Casamento achado ↔ gabarito

1. **Determinístico primeiro**: arquivo bate com `match.files` e todas as `keywords`
   aparecem no título ou detalhe (regex, sem caixa).
2. **Juiz depois**: para o que sobrou, um modelo forte recebe o achado e a lista do
   gabarito e responde em JSON: `matches: <id> | none`, `plausible: true|false`.
3. Achados sem par no gabarito e que o juiz marca como não plausíveis contam como falsos
   positivos. Os plausíveis ficam numa fila para o dono rotular (e viram gabarito).

O prompt do juiz é fixo e versionado. Antes de confiar nele, conferir com os rótulos
humanos dos primeiros casos.

### Números

| Métrica | Conta |
|---|---|
| Precisão | TP / (TP + FP). FP = bateu em `false_positives` ou juiz disse não plausível |
| Recall | TP / itens de `expected` |
| Gravidade | % de TP com prioridade igual ao gabarito; erro de P0/P1 pesa dobrado |
| Falso alarme bloqueante | nº de FP com P0/P1. Meta: zero |
| JSON válido | % de reviews que o `parse_review` lê sem cair no fallback |
| Custo | `usage.cost` médio por review (já vem do gateway) e tokens |

Score escalar por caso, para o GEPA e para o gate:

```text
score = F0.5(precisão, recall) - 0.1 × erros de gravidade - 0.3 × FP bloqueantes
score = 0 se o JSON não parseia
```

F0.5 pesa precisão mais que recall. Motivo: o CriticGPT mostrou que achado inventado custa
caro; o leitor para de confiar no bot. Um miss custa menos que um alarme falso.

### Ruído

O modelo varia mesmo com `temperature: 0.1`. Cada caso roda 3 vezes; usa a média. O
relatório mostra a variação para não comemorar ruído.

## 3. Sinais de feedback do GitHub

Sinais são fracos. Eles geram **rascunhos** de casos. Um humano confirma. É o filtro humano
do Warp e do hermes-agent-self-evolution.

| Sinal | Como chega | Hoje |
|---|---|---|
| 👍/👎 no comentário do Bug Sweeper | GitHub **não** manda webhook de reaction. Polling em `GET /repos/{o}/{r}/issues/comments/{id}/reactions` | não coletado |
| Resposta humana corrigindo | `issue_comment.created` já chega, mas `events.py` descarta se não tem a menção | descartado |
| Comentário de review na linha | `pull_request_review_comment` e `pull_request_review`; precisa assinar no App | não assinado |
| Achado virou commit | `pull_request.synchronize` já chega. Comparar arquivos/linhas do commit novo com `file`/`line` dos achados anteriores | chega, não usado |
| PR mergeado ou fechado | `pull_request.closed` | não tratado |

### Comandos explícitos (sinal forte, barato)

Uma reaction vale para o comentário inteiro, não para um achado. Então:

- Numerar os achados no comentário: `F1`, `F2`, ...
- Aceitar comandos pela menção que já existe:
  - `@crabsweeper fp F2 <motivo>`: falso positivo
  - `@crabsweeper miss <descrição>`: algo que faltou
  - `@crabsweeper severity F1 P3`: gravidade errada
- Hoje **qualquer** menção dispara re-review. `events.py` precisa separar comando de
  feedback de `re-review`.

### Onde guardar

Sem banco, para o app continuar portável (local, VPS, Databricks):

- O comentário ganha um bloco oculto `<!-- crabsweeper-meta {...} -->` com versão do
  prompt (hash de `SYSTEM_PROMPT`), modelo, head SHA e a lista de achados (`id`, `file`,
  `line`, `priority`). Assim o feedback sabe a que versão se refere.
- Cada review e cada sinal viram uma linha num log JSONL (`CRABSWEEPER_FEEDBACK_LOG`).
  Vazio = desligado.
- Um script offline (`scripts/harvest_feedback.py`) lê o log, faz o polling de reactions e
  gera rascunhos de `case.yaml`.

## 4. O loop GEPA

### Por que GEPA

O GEPA (arXiv 2507.19457, `gepa-ai/gepa`, também `dspy.GEPA`) evolui texto. Ele roda o
sistema, lê o trace e a crítica de cada caso, e pede a um modelo de reflexão uma versão
melhor do texto. Mantém uma fronteira de Pareto: um candidato fica se for o melhor em
algum caso, não só na média. No paper, bateu GRPO com até 35x menos rollouts. Serve para
eval pequeno e caro, que é o nosso caso.

O hermes-agent-self-evolution da Nous Research faz o mesmo com arquivos `SKILL.md`, com
gate humano. `review_rules.md` é o nosso `SKILL.md`.

### O que é otimizado

Candidato = dicionário de componentes de texto:

| Componente | Conteúdo | Evolui? |
|---|---|---|
| `persona` | voz de orc, campos de prosa | não, congelado |
| `output_schema` | shape do JSON que `parse_review` lê | não, congelado |
| `review_guidance` | "Review the pull request for..." e a linha "Rules: ..." do `BASE_PROMPT` | sim |
| `review_rules` | `review_rules.md` inteiro | sim |

Pré-requisito: quebrar `BASE_PROMPT` nessas partes. O prompt final continua idêntico até
o primeiro candidato ganhar.

### Modelos

- **Modelo de tarefa**: `z-ai/glm-5.3-flash`, o mesmo de produção. Otimizar com outro
  modelo não garante ganho no de produção.
- **Modelo de reflexão**: um modelo forte (ex.: `claude-opus-5-5`). Poucas chamadas, alto
  valor. Ele lê traces e propõe texto.
- **Juiz**: forte e diferente do modelo de reflexão (ex.: `claude-sonnet-5-5`), para o
  otimizador não aprender o gosto de quem propõe.

### Adapter

Um `GEPAAdapter` próprio, em `evals/gepa_adapter.py`:

- `evaluate(batch, candidate)`: monta o system prompt com o candidato, chama o mesmo
  código de `ai.review` sobre o `input.json` de cada caso, devolve o score da seção 2.
- `make_reflective_dataset(...)`: para cada caso, entrega ao modelo de reflexão o input
  (resumido), os achados gerados e o feedback em texto: "FP: field-not-validated
  (motivo: ...)", "miss: infra-resource-destroyed", "F1 deveria ser P3".

O feedback em texto é o que faz o GEPA funcionar. O motivo do gabarito vai junto.

### Orçamento

- `max_metric_calls` entre 150 e 300 rollouts por rodada.
- Custo estimado por rodada: rollouts × custo médio do glm + ~30 chamadas de reflexão +
  chamadas de juiz. Ordem de grandeza: US$ 5 a 15. A fase 1 mede o custo real por review.
- Teto fixo por rodada (`--max-usd`). Passou, para e reporta.

### Frequência

- Não roda em toda correção. Roda quando o eval ganhou 5 casos novos, ou uma vez por mês.
- Disparo manual primeiro (script local). Depois, `workflow_dispatch` agendado num repo
  privado, porque os casos são privados.

### Gate

Um candidato vira PR só se, no **holdout** e com 3 execuções por caso:

1. Score médio ≥ atual + 0,05.
2. Nenhum caso piora: nenhum FP conhecido volta, nenhum P0/P1 esperado some.
3. FP bloqueantes = 0 e JSON válido = 100%.
4. Custo médio ≤ 1,2× o atual.
5. `review_rules.md` dentro do teto: no máximo ~12 regras e ~1.500 palavras.
6. `tests/test_review_rules.py` passa (inclusive o teste de regras sem nome de repo).

Se passar, o script abre um PR com o diff do texto, a tabela antes/depois por caso e o
custo da rodada. O dono lê e faz o merge. Nada é aplicado sozinho.

### Contra o inchaço de regras

Na prática, guardar muitas lições fracas piorou os reviews. Então:

- Cada regra cita ao menos um caso que ela conserta (comentário no `.md` ou no PR).
- **Ablação** a cada rodada: tirar uma regra por vez e rodar o eval. Regra que não muda
  o score sai.
- Regras parecidas viram uma. O modelo de reflexão recebe o teto como instrução.
- Regras continuam genéricas, sem nome de repo, como hoje.

## 5. Lacunas que vêm antes, em ordem

1. **Corte de diff burro** (alto impacto, barato). Hoje corta em 24k na ordem alfabética.
   No primeiro caso isso causou 2 FPs e o miss. Fazer: pular lockfiles, binários e
   gerados (`*.lock`, `*.zip`); ordenar por risco (infra, `src/`, testes, docs); teto
   por arquivo; listar no prompt os arquivos que ficaram de fora. Medir no eval.
2. **Ler arquivos fora do diff** (alto impacto, médio). Vários FPs são "X não é
   validado" quando X está em outro arquivo. Fazer: contents API no head SHA para os
   arquivos tocados (versão inteira) e os que eles importam. Depois, uma tool de busca
   (`search_code` ou `git grep` num clone raso) num loop curto de tool calls. A permissão
   `Contents: Read` já existe.
3. **Snapshot e versão do prompt** (baixo custo). Serializar o input do review e o hash do
   prompt. Sem isso não existe eval reproduzível nem feedback ligado à versão.
4. **Comandos de feedback e achados numerados** (baixo custo). Ver seção 3.
5. **Sinais verificáveis** (médio). Como no CRScore++: rodar linters e detectores
   baratos (ruff, `terraform validate`, tflint) e usar como evidência no prompt e como
   sinal extra no score. Fica para depois do GEPA básico.

## 6. Fases

| Fase | Entrega | Esforço |
|---|---|---|
| 1. Eval mínimo | `evals/` com schema, loader, scorer determinístico + juiz, CLI `uv run python -m evals.run`; primeiro caso real no repo privado; 1 caso sintético público para CI; relatório com precisão, recall, gravidade e custo | 2 a 3 dias |
| 2. Lacunas 1 e 3 | triagem do diff; snapshot + hash do prompt no comentário; antes/depois no eval | 1 a 2 dias |
| 3. Feedback | achados numerados, comandos `fp`/`miss`/`severity`, log JSONL, `harvest_feedback.py`, `add_case.py`; chegar a 10 casos | 2 a 3 dias + uso real |
| 4. Lacuna 2 | contents API para arquivos tocados; depois busca; medir no eval | 2 a 4 dias |
| 5. GEPA manual | split de `BASE_PROMPT`, `GEPAAdapter`, rodada local com teto de custo, gate, PR gerado | 3 a 5 dias |
| 6. GEPA agendado | workflow mensal no repo privado, ablação de regras, PR automático | 1 a 2 dias |

A fase 1 já paga sozinha: transforma `review_rules.md` de "texto que parece certo" em
"texto que melhora um número". As fases 2 e 4 provavelmente dão mais ganho que o GEPA.
O GEPA entra quando o input estiver bom e houver casos suficientes.

## Riscos

- **Overfit em poucos casos.** Mitigação: holdout, 30 casos antes de confiar, regras
  genéricas.
- **Juiz errado.** Mitigação: match determinístico primeiro; conferir o juiz contra
  rótulos humanos; fila de achados plausíveis para o dono.
- **Dados privados num repo público.** Mitigação: casos reais só no repo privado; logs
  sem patch, só ids e metadados.
- **Custo.** Mitigação: teto por rodada; modelo de tarefa barato; rodada mensal.

## Referências

- GEPA: arXiv 2507.19457; github.com/gepa-ai/gepa; `dspy.GEPA`.
- Nous Research, hermes-agent-self-evolution: DSPy + GEPA evoluindo `SKILL.md`, gate humano.
- CRScore++: arXiv 2506.00296. Sinais verificáveis + juiz LLM como recompensa.
- CriticGPT: arXiv 2407.00215. Crítico + humano acha mais bugs com menos alucinação.
- Warp no blog da Anthropic: claude.com/blog/how-warp-builds-self-improving-agents-on-claude.
  Feedback vira Skill, humano filtra.
