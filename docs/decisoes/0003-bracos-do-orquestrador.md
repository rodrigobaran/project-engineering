# 0003. Os braços do orquestrador: livro de custo com reserva, onde cada papel roda, identidade e trava

Data: 2026-11-30 · Estado: aceita (PR #14)

## Contexto
O ADR 0002 decidiu o motor: fluxo em código, estado no GitHub, chamadas diretas às APIs, teto duro de gasto
e um GitHub App próprio. O núcleo já existe e é testado sem rede (`roteamento.py`, `custo.py`, `chamada.py`,
`anthropic.py`). Falta o que faz o motor agir sozinho: onde ele roda, onde guarda o que gastou, com que
identidade escreve nos repositórios-alvo e o que o impede de rodar por ordem de quem não deve.

A revisão independente de 23/11/2026 achou quatro buracos que precisam ser fechados antes disso:
1. **O teto não é duro.** `autorizar` (`fabrica/custo.py`) lê o gasto e libera a chamada, sem reservar
   nada. Duas chamadas ao mesmo tempo passam juntas do teto.
2. **O livro some.** O JSONL fica no disco do runner e desaparece no fim da execução. Na execução seguinte
   o gasto do dia volta a zero.
3. **Gasto desconhecido conta zero.** Quando o pedido pode ter sido cobrado mas o uso não voltou (erro do
   fornecedor no meio do stream, resposta malformada, erro inesperado), `chamada.py` registra custo zero.
   A escrita de cache já conta como entrada dobrada, o lado seguro no preço, mas isso infla a entrada e pode
   levar a chamada para a faixa de preço longa.
4. **Nada impõe o ok do responsável.** Hoje os agentes abrem PR com o token da própria pessoa, e o ruleset
   exige 0 aprovações.

Há duas restrições novas desde o ADR 0002:
- **Minutos de Actions.** A fábrica é pública e não paga Actions. Repositório privado paga, e a conta do
  responsável já gasta perto dos 2.000 minutos do plano grátis com os projetos privados que tem.
- **Sigilo.** Log de Actions em repositório público é público. Nome de tarefa, texto de issue e nome de
  cliente não podem aparecer lá.

## Decisão

1. **Um repositório privado de estado.** O orquestrador roda num repositório privado, `fabrica-estado`.
   Ele guarda:
   - o workflow do orquestrador, que faz checkout da fábrica numa tag fixa;
   - os secrets: as chaves das APIs e a chave privada do App;
   - o livro de custo.
   A fábrica continua pública e só com código: nenhum secret, nenhum log de tarefa, nenhum nome de cliente.

2. **O livro de custo vive no `fabrica-estado`, com reserva antes da chamada.**
   - Um arquivo por mês UTC: `custo/AAAA-MM.jsonl`, só de acréscimo. *Atualização de 01/12/2026, no PR do
     livro:* um arquivo só, `custo/livro.jsonl`, que começa por uma linha `abertura` com o mês. Na troca de
     mês, o livro é copiado para `custo/arquivo/AAAA-MM.jsonl` e recomeça com uma abertura que leva as reservas
     abertas e o histórico de cada tarefa. Com um arquivo por mês, cada `sha` protegia só o seu arquivo, e a
     revisão independente achou três caminhos para duas execuções passarem juntas do teto na virada do mês.
   - A API de conteúdo do GitHub regrava o arquivo inteiro e só aceita a escrita se o `sha` enviado for o do
     arquivo atual. É controle otimista de versão, não um mutex, e não precisa de serviço novo nem de
     dependência: é `urllib` contra a API que a fábrica já usa.
   - **Autorizar e reservar são um passo só.** Ler o arquivo, somar o gasto, conferir os três tetos (tarefa,
     dia, mês) e gravar a linha `reserva`, com um id único e o custo máximo da chamada. Se a escrita for
     recusada porque outro processo gravou antes, o passo recomeça do zero: relê, soma de novo e confere os
     tetos de novo. Uma reserva já autorizada nunca é reaplicada sobre um arquivo novo.
   - **A chamada só sai depois que a reserva foi gravada.**
   - **Liquidação:** depois da chamada, uma linha `liquidacao` com o id da reserva e o custo real, no arquivo
     do mês da reserva. Cada reserva tem no máximo uma liquidação: uma segunda é erro.
   - **Resposta perdida na escrita:** se a API não responder, o orquestrador relê o arquivo e procura o próprio
     id antes de tentar de novo, para não gravar a mesma reserva duas vezes.
   - **Retomada:** ao retomar uma tarefa, uma reserva aberta dela é tratada como chamada talvez enviada. A
     chamada não é repetida às cegas: a reserva fica aberta, e a tarefa vai para `precisa-humano`.
   - **Gasto = liquidações + reservas abertas.** Reserva sem liquidação conta pelo máximo até que o responsável
     a feche à mão, com o valor do console. Esse é o lado seguro.
   - **Custo desconhecido = máximo.** Todo caso em que o pedido pode ter chegado ao fornecedor e o uso não
     voltou liquida pelo máximo, com o resultado `incerto`: queda de rede depois do envio, erro no meio do
     stream, resposta malformada, erro inesperado. O console do fornecedor continua sendo a fonte da verdade,
     e a conciliação é manual.
   - **Viradas de período:** o teto do dia usa o dia UTC da reserva e o teto do mês, o mês UTC da reserva. O
     teto da tarefa lê o arquivo do mês corrente e o do anterior; tarefa que passe de um mês vai para
     `precisa-humano`. Reserva aberta de um mês anterior continua contando até ser fechada.
   - Custo negativo é erro. Escrita de cache ganha campo e preço próprios, também no custo máximo.
   - **Teto mensal no código**, `ORQ_TETO_MES_USD=100`, além dos de tarefa e de dia. Em alguns consoles o
     limite de US$ 100 só avisa.
   - **Limite que sobra:** o custo máximo depende da contagem de entrada, que na Anthropic é estimativa com 2%
     de margem. Quando o custo real passa do máximo, `chamada.py` já registra e para, mas depois da cobrança.
     O modo sombra mede a diferença entre contagem e uso real, e a margem é ajustada com esse número.

3. **Uma execução por alvo de cada vez.** O workflow usa `concurrency` por repositório-alvo, sem cancelar a
   execução em curso. Isso não basta para o dinheiro: alvos diferentes rodam em paralelo e dividem os tetos do
   dia e do mês, e por padrão a fila de Actions guarda só uma execução pendente por grupo. Quem garante o
   dinheiro é a trava do item 2.

4. **Onde cada papel roda.**
   - **Triagem, planejador e revisores** são uma chamada de API cada. Rodam no workflow do `fabrica-estado`,
     em minutos curtos, e passam um a um pela reserva do item 2.
   - **O implementador** é um agente de código headless (Claude Code ou Codex) que faz muitas chamadas por
     conta própria. A reserva sozinha não o corta: reservar US$ 3 não impede o agente de gastar US$ 8. Por isso
     ele roda num job do `fabrica-estado` assim:
     - **Um medidor na frente do agente.** O job sobe um proxy local, só com a biblioteca padrão, que guarda a
       chave da API, encaminha as chamadas do agente ao fornecedor, soma o custo de cada resposta e recusa a
       próxima chamada quando o orçamento da execução acaba. O agente aponta para o proxy pela URL base da API
       e nunca recebe a chave. É o corte por execução, e é também a separação de credenciais do ADR 0002,
       item 8.
     - **Isolamento.** O agente e os testes que ele roda ficam num contêiner sem a chave da API, sem a chave do
       App, sem acesso de escrita ao livro e com saída de rede só para o proxy e para o que a tarefa exigir.
       A lista exata sai no PR do executor.
     - **Reserva do orçamento inteiro** da execução (US$ 3) no livro antes de começar, para que os tetos do dia
       e do mês enxerguem a execução desde o início. A liquidação no fim usa a soma do medidor.
     - `timeout-minutes` no job, e uma chave de API só do executor, num workspace ou projeto separado no
       console, com limite de gasto próprio, como segunda barreira.
     - **Sem o medidor, não há fase 2.** Até ele existir, o teto do implementador não é duro.
   - Rodar o implementador na máquina do responsável, com as assinaturas já pagas, fica para depois do modo
     sombra, com números na mão. Se vier, será num ambiente isolado (máquina virtual ou contêiner, com usuário
     próprio), nunca na máquina de trabalho, onde estão os dados pessoais e profissionais do responsável.
     Antes disso, os termos de uso das assinaturas para automação precisam ser conferidos.

5. **Identidade: o GitHub App da fábrica.**
   - Permissões: `contents`, `pull_requests`, `issues` e `checks` para escrita, `metadata` para leitura. Sem
     `administration` e sem `workflows`: o App não muda ruleset nem arquivo em `.github/workflows/`.
   - Com `contents`, o App ainda pode mudar scripts que a CI executa. Os conhecidos (`scripts/verificar`,
     `scripts/testar`, `.github/`) já são classe A em `fabrica/classe.py`, e o alvo declara os outros no
     `projeto.toml`. Classe A nunca entra sem o responsável.
   - Instalado só no `fabrica-estado` e nos repositórios-alvo. O token de cada execução é pedido para um
     repositório só e vale 1 hora.
   - O App abre o PR. Os commits saem com autor e committer do responsável, e a descrição do PR registra
     fornecedor, modelo e custo de cada papel (ADR 0002, item 7).
   - **A aprovação do responsável passa a ser imposta pelo ruleset do alvo**, e isso só vale com tudo isto
     ligado: PR obrigatório, 1 aprovação, revisão de CODEOWNERS com o responsável dono de todos os caminhos,
     aprovação descartada a cada novo push, aprovação do último push exigida e nenhum bypass para o App.
   - **O merge é sempre do responsável** até o fim da fase 4. Merge automático de classe C, se vier, é outro ADR.

6. **Trava: quem pode acionar, e para onde vai o que sai.**
   - O orquestrador só começa por `workflow_dispatch` ou por um rótulo (`fabrica:triagem`) posto por alguém
     com permissão de escrita no alvo. O script confere essa permissão pela API antes de gastar.
   - Nenhum workflow do orquestrador usa `pull_request_target` nem roda em PR de fork.
   - A fábrica pública não tem workflow do orquestrador.
   - **O que sai de um alvo volta só para o mesmo alvo:** comentário, `plano.md`, PR e check run vão para o
     repositório de onde veio a issue. Nada vai para a fábrica pública nem para outro alvo, e o token de cada
     execução, de um repositório só, reforça isso.
   - O envio de conteúdo do alvo aos fornecedores segue a regra de dado pessoal do ADR 0002.
   - Texto de issue, comentário e diff continua entrando como dado delimitado, nunca como instrução
     (ADR 0002, item 8). Delimitar não impede injeção de instrução; por isso a defesa que conta é a do item 4:
     o agente não tem com que vazar chave nem gastar além do orçamento.

7. **Em fases, cada uma com critério de saída.**

| Fase | O que liga | Sai da fase quando |
|---|---|---|
| 0. Pré-requisitos | Bloqueio de redirecionamento no transporte, livro com reserva, revisor derivado do autor | Testes sem rede provam que duas autorizações simultâneas não passam juntas do teto, que o livro sobrevive entre execuções e que custo desconhecido conta o máximo |
| 1. Sombra | Triagem e plano em issues reais; o `plano.md` vai como comentário. Nenhum código é escrito | 10 issues, plano útil em pelo menos 7 na avaliação do responsável, custo por tarefa e erro da contagem medidos |
| 2. Implementador | Só depois do perfil de CI enxuta no padrão e com o medidor e o contêiner do item 4. O App abre o PR como rascunho. Tarefa cujo diff dá classe A para em `precisa-humano` | 5 PRs de classe B ou C aceitos, minutos e custo medidos |
| 3. Revisor | Check run do revisor de outro fornecedor; limites de 3 falhas de CI e 2 reprovações | O laço completo roda sem intervenção até o pedido de aprovação |
| 4. Classe A | Implementador A (Opus 5.5) e revisor de segurança | Fecha as 10 tarefas do bake-off do ADR 0002 |

## Alternativas consideradas
| Opção | Por que não |
|---|---|
| Rodar o orquestrador na fábrica pública, onde Actions é de graça | O log é público: texto de issue e nome de cliente ficariam à vista. E os secrets morariam no repositório que recebe PR de fora |
| Livro em cache ou artefato do Actions | O cache pode ser apagado, e nenhum dos dois tem escrita condicional: não serve de trava |
| Livro em comentário de issue | Só de acréscimo, mas sem escrita condicional: duas execuções gravam juntas |
| Livro num banco externo (SQLite num servidor, Supabase) | Um serviço a mais para manter e proteger, e dependência nova contra o ADR 0001 |
| Só o `concurrency` do Actions, sem trava no livro | Alvos diferentes rodam em paralelo e dividem os tetos do dia e do mês |
| Implementador com chave própria e só o limite do console, sem medidor | O limite do console é mensal, em alguns fornecedores só avisa, e o agente teria a chave na mão |
| Implementador no runner self-hosted da máquina do responsável, já | Economiza minutos e usa as assinaturas, mas põe um agente que lê texto não confiável na máquina com os dados de trabalho. O fluxo também para quando a máquina desliga. Fica para depois do modo sombra, isolado |
| Agente de nuvem pronto (Codex cloud, Claude Code na web) como implementador | Possível como executor, não como motor (ADR 0002). Falta conferir se dá para acionar e medir o custo de forma programática. Entra na comparação da fase 2, se o custo do runner pesar |
| Dois ADRs: um para o dinheiro, outro para execução, identidade e trava | Cada metade sozinha não deixa o orquestrador agir com segurança, e as fases cruzam as duas |
| Token pessoal do responsável em vez do App | É o que acontece hoje: o autor do PR é quem aprova, e o ok não pode ser exigido |

## Decisões do responsável (30/11/2026)
1. **Repositório de estado:** `fabrica-estado`, privado.
2. **Teto mensal no código:** `ORQ_TETO_MES_USD=100`, no total de todos os fornecedores, para começar.
3. **Orçamento de uma execução do implementador:** US$ 3, abaixo do teto de US$ 5 da tarefa.
4. **Saída do modo sombra:** 10 issues reais, com plano útil em pelo menos 7.
5. **Onde roda o implementador da fase 2:** no `fabrica-estado`, que concentra os secrets e o log num lugar só.
6. **Minutos:** a fase 2 só começa depois do perfil de CI enxuta no padrão.
7. **Um ADR só.** Dinheiro, execução, identidade e trava andam juntos, porque nenhum deles basta sozinho
   para o orquestrador agir.

## A conferir antes do código
- O código exato com que a API de conteúdo do GitHub recusa uma escrita com `sha` desatualizado; o teste
  sem rede grava essa resposta.
- **O plano do GitHub dos alvos.** Ruleset e proteção de branch em repositório privado de conta pessoal pedem
  plano pago. Sem ele, a aprovação do item 5 não existe nos alvos privados, e a fase 2 não começa.
- Se o console de cada fornecedor permite workspace ou projeto com limite de gasto que corta, e não só avisa.
- Como Claude Code e Codex aceitam uma URL base da API em modo headless, para o medidor do item 4.
- Os termos de uso das assinaturas para automação, antes de qualquer executor fora da API.

## Consequências
- O teto passa a ser duro para as chamadas de papel, com o limite que sobra da contagem de entrada. Para o
  implementador, passa a ser duro quando o medidor existir. O custo é de duas escritas na API do GitHub por
  chamada, e de barrar às vezes uma chamada que caberia.
- O `orquestrador/README.md` hoje diz que o gasto nunca passa do teto. O PR do livro corrige a frase.
- O gasto fica num lugar só, privado, auditável e versionado. O responsável fecha à mão as reservas abertas e
  as incertas.
- A fábrica pública fica sem nenhum secret quando a checagem de termos sair da CI.
- O ok do responsável passa a ser exigido pelo ruleset nos alvos. Na própria fábrica, isso continua pendente
  até os agentes que trabalham nela também usarem o App.
- O orquestrador passa a depender da API do GitHub para gastar: se ela cair, nada é chamado. É o lado seguro.

## PRs que saem deste ADR
1. `fix(transporte): bloquear redirecionamentos` (pré-requisito).
2. `feat(custo): livro com reserva e trava no repositório de estado`: substitui o `Livro` em disco. Com
   testes sem rede: corrida simulada com escrita recusada, reautorização depois da recusa, resposta perdida,
   liquidação dupla, retomada com reserva aberta, virada de dia e de mês, custo desconhecido, custo negativo,
   escrita de cache.
3. `fix(roteamento): revisor derivado do autor; validade dos preços`.
4. `feat(orquestrador): cliente do Google`, para que a fase 3 tenha revisor.
5. `feat(orquestrador): modo sombra`: `orquestrar.py` com triagem e plano, a trava de permissão e o
   workflow de exemplo para o `fabrica-estado`.
6. `feat(orquestrador): medidor e contêiner do implementador` (antes da fase 2).
7. `feat(orquestrador): executor do implementador` (fase 2).
8. `feat(orquestrador): check run do revisor e limites do laço` (fase 3).

Ações do responsável, fora de PR: criar o `fabrica-estado`, criar o App com as permissões do item 5, instalar
nos alvos, pôr as chaves nos secrets do `fabrica-estado`, ligar no ruleset de cada alvo as regras do item 5.
