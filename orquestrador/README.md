# Orquestrador

O motor que leva uma tarefa da triagem ao merge, decidido no ADR 0002
(`docs/decisoes/0002-orquestrador-deterministico.md`). Ele está sendo construído em PRs pequenos. O núcleo
decide **quem atende cada papel e quanto isso pode custar** e é testado sem rede e sem gasto. O primeiro
cliente de fornecedor, o da Anthropic, já faz chamadas reais.

## O que já existe

- **`roteamento.toml`:** titular e substitutos de cada papel, com preço, contexto e saída máxima de cada
  modelo. O dinheiro é lido como `Decimal`, sem passar por `float`.
- **`fabrica/roteamento.py`:** lê o arquivo com conferência estrita (campo desconhecido é erro) e tira da
  fila, com o motivo, todo candidato que não pode atender:
  - modelo sem preço ou sem contexto declarado;
  - modelo com preço vencido (`valido_ate` no passado);
  - revisor do mesmo fornecedor do autor do PR;
  - modelo que exige retenção de dados, em projeto de cliente com dado pessoal;
  - entrada acima de 70% do contexto do modelo.

  O papel de revisão sai do fornecedor do autor: `papel_de_revisao` acha o único papel que revisa (`pr` ou
  `seguranca`) PRs daquele fornecedor, e pedir o papel de outro autor é erro.
- **`fabrica/custo.py`:** o livro de custo com reserva e os tetos por tarefa, por dia e por mês
  (`ORQ_TETO_TAREFA_USD` e `ORQ_TETO_DIA_USD`, sem os quais nenhuma chamada é feita, e `ORQ_TETO_MES_USD`,
  que sem variável é US$ 100). Decidido no ADR 0003.
- **`fabrica/estado.py`:** onde o livro fica. No GitHub, no repositório privado de estado (`ORQ_ESTADO_REPO`,
  `ORQ_ESTADO_TOKEN` e, se não for a `main`, `ORQ_ESTADO_BRANCH`). Numa pasta local, para o contrato e os
  testes.
- **`fabrica/chamada.py`:** uma chamada de papel com contagem da entrada, teto, nova tentativa, substituto e
  validação da saída pelo schema. O cliente que fala com o fornecedor entra por parâmetro, e modelo de
  fornecedor sem cliente é pulado, com o motivo.
- **`fabrica/anthropic.py`:** o cliente da API da Anthropic, só com a biblioteca padrão
  (`fabrica/transporte.py`). Conta a entrada com `count_tokens`, chama com streaming e pede a saída
  estruturada quando o papel tem schema. A chave vem de `ANTHROPIC_API_KEY`.
- **`fabrica/contrato.py` e o workflow `contrato`:** uma chamada real e mínima ao Haiku, disparada à mão, que
  confere se as respostas de teste ainda batem com a API. Custa menos de US$ 0,001.

```
python -m fabrica roteamento                      # ordem por papel e quem fica de fora
python -m fabrica roteamento --dado-pessoal --autor openai --tokens 400000
python -m fabrica contrato anthropic              # chamada real; precisa de ANTHROPIC_API_KEY
```

## Por que sem o SDK oficial

O SDK da Anthropic seria dependência nova, e a fábrica só usa a biblioteca padrão (uma dependência pede ADR).
Ele também faz nova tentativa sozinho, o que duplicaria a regra de `chamada.py`. O preço é manter o formato
das respostas à mão. Para isso servem as respostas de teste em `tests/respostas/anthropic/`, montadas a partir
da documentação, e o contrato, que confere esse formato contra a API de verdade.

O `fallbacks` do servidor da Anthropic fica desligado. Numa recusa, ele trocaria de modelo dentro da própria
chamada, com outro preço, fora da tabela de roteamento e do livro. A troca é feita aqui, à vista.

## O teto usa o custo máximo, não o esperado

Antes de cada tentativa, o teto soma o que a tarefa, o dia e o mês já gastaram com o **mais** que a chamada
pode custar: a entrada contada mais a saída máxima pedida, no preço da faixa que vale para aquela entrada. Na
Anthropic, a entrada conta pelo preço da escrita de cache, o dobro, porque é o mais que ela pode custar. O
preço disso é barrar, às vezes, uma chamada que caberia.

O gasto só passa do teto num caso: quando a contagem de entrada do fornecedor, que é estimativa, fica abaixo do
que ele cobra. Aí o custo real passa do máximo, e a chamada para com `ErroCusto`, mas depois da cobrança.

A entrada é contada pelo fornecedor de cada candidato, antes da primeira tentativa nele, porque cada
fornecedor tem o seu tokenizador. A contagem da Anthropic é uma estimativa, então leva 2% de margem para cima.
A mesma contagem decide se a entrada cabe nos 70% do contexto.

A consequência prática: `max_saida` é decisão de custo. Com 128 mil tokens de saída, uma chamada do Fable 5.2
pode custar US$ 5,12, mais que o teto de uma tarefa (US$ 5). Cada papel vai pedir a saída de que precisa.

Quando o teto é atingido, a tarefa para. O orquestrador não troca, em silêncio, para um modelo mais barato,
porque isso trocaria qualidade por orçamento sem ninguém ver.

## Como uma chamada termina

| Situação | O que acontece |
|---|---|
| Resposta válida | Volta a saída, e o custo real liquida a reserva |
| 429 ou 529 (limite de taxa, sobrecarga) | Espera o `retry-after` (ou `espera_padrao_s`) e tenta de novo; na segunda falha, vai ao substituto. Não é cobrado |
| 408, outro 5xx, rede que cai ou resposta que para no meio | Mesma regra, mas conta o máximo (`incerto`): o pedido pode ter sido processado, e não há como saber o que foi cobrado |
| Resposta sem o uso (`usage`) | Volta a saída, e conta o máximo (`incerto`) |
| `retry-after` acima de `espera_maxima_s` | Vai direto ao substituto, sem esperar |
| Recusa | Mesma regra do erro transitório. O uso que o fornecedor informar entra no gasto; sem uso, conta o máximo |
| Saída fora do schema | Tenta de novo e, depois, o substituto. A saída nunca é consertada, e a ruim também é paga |
| Saída truncada no `max_saida` | Para sem trocar e paga: o limite do papel está errado, e outro modelo esconderia isso |
| Limite de gasto do console (429 da Anthropic) | Para sem trocar: é um teto, não uma falha |
| Outro erro (chave inválida, pedido malformado) | Para sem trocar: trocar de fornecedor esconderia o defeito. A recusa do pedido antes de gerar (400, 401, 403, 404, 413) não é cobrada; o resto, inclusive erro fora de uma resposta HTTP, conta o máximo |
| Redirecionamento (3xx) | Para sem trocar e sem seguir: seguir levaria a chave da API a outro endereço |
| Teto atingido | Para antes de chamar, sem reservar |
| Reserva aberta da tarefa | `PrecisaHumano`, sem chamar: uma execução anterior parou entre a chamada e a liquidação |
| Fornecedor sem cliente | O modelo é pulado, com o motivo |
| Ninguém atende | `PrecisaHumano`, com o motivo de cada modelo |

## O livro de custo

Um arquivo por mês UTC, `custo/AAAA-MM.jsonl`, só de acréscimo, no repositório privado de estado. Cada
tentativa vira duas linhas:

- **`reserva`**, antes da chamada: id, tarefa, papel, fornecedor, modelo, tentativa, SHA e o custo máximo.
  Ler o arquivo, somar o gasto, conferir os três tetos e gravar a reserva são um passo só. A escrita manda o
  `sha` do arquivo lido; se outro processo gravou antes, o GitHub recusa, e o passo recomeça do zero, com a
  soma de novo. A chamada só sai depois que a reserva foi gravada.
- **`liquidacao`**, depois: o resultado, os tokens (entrada, saída, leitura e escrita de cache), o custo e a
  duração. Uma por reserva, no arquivo do mês da reserva.

O gasto é a soma das liquidações mais as reservas abertas, pelo máximo. Quando a escrita fica sem resposta, o
livro é relido antes de tentar de novo, para não gravar a mesma linha duas vezes. Linha ilegível no livro é
erro: sem o livro inteiro, não há como saber o gasto.

O dia e o mês são os da reserva, em UTC. O teto da tarefa lê o mês corrente e o anterior; tarefa que começou
antes disso vai para o responsável.

**Virada do mês.** A primeira reserva de um mês grava uma linha `virada` no arquivo do mês anterior, com o
`sha` dele, e só depois grava a própria. Depois da virada, o mês fechado não aceita reserva: uma execução com o
relógio atrasado para, em vez de gravar no mês velho enquanto outra já gasta no novo. A virada parte da virada
do último mês que tem arquivo, mesmo com meses sem nenhuma reserva no meio, e leva adiante as reservas ainda
abertas, de qualquer mês, e o início de cada tarefa vista no último ano. Reserva aberta de um mês anterior
conta no mês corrente e bloqueia a sua tarefa até ser fechada.

**O que o responsável fecha à mão.** O console do fornecedor é a fonte da verdade. Reserva aberta (a execução
parou entre a chamada e a liquidação) fecha com uma linha `liquidacao` de resultado `manual` e o valor do
console. Liquidação `incerto` ganha uma linha `conciliacao`, com o mesmo id e o valor do console. As duas
entram num commit no repositório de estado.

Os motivos de cada troca de modelo voltam no resultado da chamada (`Resultado.motivos`), para a descrição do
PR, e no `PrecisaHumano`.

## Preços

Os preços foram conferidos em 20/11/2026, em US$ por milhão de tokens. Cada preço no `roteamento.toml` declara
a `fonte` e o dia em que foi conferido (`conferido_em`); sem os dois, o arquivo não carrega. Quando o fornecedor
anuncia um preço de lançamento, vale o de depois: o do Gemini 4 Argon dobra em 1/12/2026, e o do Gemini 3.8
Flash, em 1/1/2027. Se um dia valer um preço com fim anunciado, `valido_ate` diz o último dia, e depois dele o
modelo sai da fila até o preço novo entrar. Preço conferido há mais de 90 dias aparece como aviso em
`fabrica roteamento`. Mudar um preço é um PR que cita a fonte, e o teste dos preços muda junto.

Três fornecedores cobram a chamada inteira numa faixa mais cara quando a entrada é longa: a Anthropic no
Haiku 5.5, acima de 100 mil tokens; o xAI, a partir de 200 mil; e a OpenAI, acima de 272 mil. A faixa olha a
entrada somada à leitura e à escrita de cache e, dentro dela, a leitura de cache é cobrada como entrada, o
lado seguro.

A escrita de cache tem preço próprio (`cache_escrita`) só onde custa mais que a entrada: na Anthropic, o dobro,
que é o preço da escrita com TTL de 1 hora. O cliente da fábrica não pede cache; se a API escrever mesmo assim,
a escrita é cobrada por esse preço.

## Ainda não está aqui

- Os clientes do Google, do xAI e da OpenAI. Até lá, os modelos deles são pulados: a triagem fica sem
  substituto, e a revisão de PR escrito por Claude termina em `PrecisaHumano`.
- O esforço e o limite de saída de cada papel, que entram junto com o fluxo.
- O executor dos papéis de agente (Claude Code e Codex no runner) e o orçamento de cada execução.
- O fluxo no GitHub: rótulos, `plano.md`, check runs, o limite de 3 falhas de CI e o GitHub App.
- O repositório de estado em si (`fabrica-estado`), o workflow que roda nele e o App: são ações do
  responsável e PRs seguintes do ADR 0003.
- Um comando para ver o gasto e as reservas abertas do mês.
