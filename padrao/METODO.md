# Método de trabalho do agente

1. **Antes de editar:** localizar o ponto de entrada, a implementação atual e os testes. Escrever em uma
   frase o resultado observável e o comportamento que precisa ser preservado.
2. **Durante:** reaproveitar o que já resolve. Cada arquivo alterado contribui para o aceite.
   Refatoração paralela vai para outro PR.
3. **Antes de entregar:** reler o diff como revisor. Procurar código morto, parâmetro sem uso, abstração
   sem necessidade, tratamento de erro que esconde falha e teste que passa com o comportamento quebrado.
   Rodar `verificar` e `testar` e registrar o resultado real no PR.
4. **Revisão independente:** o revisor recebe tarefa, critério de aceite, diff e log da CI. Cada achado
   aponta arquivo, entrada que quebra e consequência. Achado sem cenário concreto não bloqueia.

## O que cada classe pede

A classe calculada (`padrao/CLASSES.md`) decide o tamanho do ritual. Toda classe entra por PR com a CI
verde (N1); o resto encolhe com o risco. Aplicar o ritual da classe A a toda mudança gasta o tempo do
responsável e dos revisores no que não precisa deles.

| | A | B | C |
|---|---|---|---|
| Plano | Completo, com o ok do responsável antes do código | Curto, sem ok | Dispensado: a tarefa basta |
| Descrição do PR (N5) | Resultado esperado, evidência, alternativas consideradas, projetos afetados | Resultado esperado e evidência | Uma frase: o que muda e por quê |
| Revisão (N10) | Outro fornecedor, achados no PR, rodadas até aprovar | Outro modelo (outro fornecedor se tocar fluxo crítico), até aprovar | Checklist curto, uma rodada |
| Merge | Pelo responsável, depois de ler | Pelo responsável, depois da revisão aprovar | Automático com a CI verde, quando a CI calcular a classe; até lá, pelo responsável, sem plano para ler |

- Vale a classe mais severa entre a declarada e a calculada. Se o diff sobe de classe no meio do caminho,
  o ritual sobe junto.
- Mudanças C do mesmo assunto (texto, documentação, exemplo) podem ir juntas num PR só.
- A autoria (qual agente, qual modelo) vai na descrição do PR em toda classe (N11).

Proibido ao agente: editar `.fabrica/` (muda-se na fábrica), remover asserção ou teste sem dizer por quê
no PR, publicar ou enviar qualquer coisa para fora do repositório.
