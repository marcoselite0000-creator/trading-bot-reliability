# trading-bot-reliability

Quatro módulos em Python para o problema que ninguém mostra nos tutoriais de bot de trading: **fazer o sistema continuar funcionando depois que ele já está no ar.**

> **English summary** — Four Python modules addressing reliability in 24/7 trading systems: exchange clock drift on signed requests, real liveness signals for supervised processes, an in-memory WebSocket order book with a synchronous API, and live per-account fee discovery via ccxt. Each module exists because of a specific production failure, documented in its docstring.

---

## Por que isto existe

Escrever a lógica de negociação é a parte fácil. O que quebra um sistema que precisa rodar 24 horas por dia não é a estratégia — é o relógio da máquina, a resolução de DNS, o processo que continua vivo mas parou de trabalhar, a taxa que você acha que paga e não é a que paga.

Cada módulo aqui nasceu de uma falha real em produção. A docstring de cada arquivo conta **qual era o defeito, como ele se manifestava e por que a solução óbvia não funcionava**. Elas são a parte mais útil do repositório — mais que o código.

Um fio comum liga os quatro:

> **O sinal de saúde continua verde enquanto o trabalho não acontece.**

Um processo vivo não é um processo trabalhando. Um número no ticker não é o preço que você vai pagar. Uma requisição bem formada não é uma requisição aceita. Em todos os casos, o sistema *parecia* certo e não estava — e essa é a classe de defeito mais cara que existe, porque nada te avisa.

---

## Os módulos

### `ccxt_relogio.py` — desvio de relógio em requisições assinadas

Toda requisição autenticada de exchange carrega um timestamp, e a corretora rejeita se ele cair fora da janela dela. O relógio desta máquina estava **7,6 segundos atrasado**, e o sintoma era enganoso: as chaves pareciam inválidas. Três corretoras recusavam conexão por um problema que não tinha nada a ver com credencial.

O módulo mede o desvio contra o relógio de cada corretora e corrige **no cliente**, sem tocar no relógio do sistema operacional.

### `pulso.py` — prova de vida declarada pelo componente

Um supervisor precisa saber quais processos estão trabalhando. A tentação é inferir isso — pelo PID, pelo consumo de memória, pelo arquivo de log que cresce. Todas as três falham:

- **PID mente.** O Windows reaproveita número de PID; um processo novo herda a identidade de um morto.
- **Log mente.** Log é subproduto, não trabalho. Um componente pode estar processando em silêncio.
- **Memória mente.** Um componente leve e saudável parece morto ao lado de um pesado.

Aqui cada componente **declara** o próprio pulso, com a cadência que lhe é própria — e o supervisor compara contra essa cadência, não contra um número fixo. Um componente que roda de 100 em 100 minutos não pode ser julgado pela régua de um que roda a cada 5 segundos.

### `ws_feed.py` — book em memória via WebSocket, com API síncrona

Consultar o livro de ofertas por REST a cada iteração é lento e caro em rate limit. Este módulo mantém o book atualizado em memória por WebSocket e o expõe por uma **interface síncrona** — de modo que código que não é async consome o dado sem reescrita.

A docstring detalha quatro defeitos que estavam empilhados e se mascaravam entre si: resolução de DNS que funcionava no cliente síncrono e falhava no assíncrono, medição de latência inflada pelo desvio de relógio, uma condição de corrida na lista de símbolos, e um método de subscrição que entregava dados sem os campos esperados — sendo descartados em silêncio.

### `taxas_corretora.py` — taxa real da conta, não da tabela pública

Sistemas de arbitragem costumam usar taxas de um arquivo de configuração. Isso está errado por dois motivos: a taxa muda por tier de volume e por par negociado, e a taxa de futuros não é a taxa de spot.

Este módulo lê, **em modo somente leitura via ccxt**, as taxas efetivas da conta em cada corretora. A diferença entre a tabela pública e a conta real foi suficiente, no sistema de origem, para inverter qual corretora era a mais barata.

---

## Instalação

```bash
pip install -r requirements.txt
```

Os módulos são independentes entre si, com uma exceção: `taxas_corretora.py` usa `ccxt_relogio.py` quando ele está presente.

## Uso

```python
# 1. Corrigir o desvio de relógio antes de qualquer chamada assinada.
#    Retorna o desvio aplicado em ms. Se a corretora não responder a hora,
#    deixa como estava — nunca piora o cliente.
import ccxt, ccxt_relogio
ex = ccxt.binance({"apiKey": SUA_CHAVE, "secret": SEU_SEGREDO})
desvio_ms = ccxt_relogio.sincronizar(ex)

# 2. Ler as taxas efetivas da conta em todas as corretoras configuradas.
import taxas_corretora
taxas = taxas_corretora.snapshot()          # todas, em paralelo
uma   = taxas_corretora.coletar_uma("binance", credenciais)

# 3. Manter o book em memória por WebSocket e consultar de código síncrono.
#    Os alvos são pares (corretora, símbolo). iniciar() devolve o próprio feed.
from ws_feed import WSFeed
feed = WSFeed([("binance", "BTC/USDT"), ("bybit", "BTC/USDT")]).iniciar()
bid, ask = feed.topo("binance", "BTC/USDT")
idade_s  = feed.idade("binance", "BTC/USDT")   # há quanto tempo esse dado chegou
feed.parar()

# 4. Declarar e verificar sinal de vida de um componente.
import pulso
pulso.bater("meu_componente", intervalo_s=30)   # o componente declara que trabalhou
pulso.estado("meu_componente")                  # o supervisor consulta
```

### Verificação

Os quatro módulos trazem `selftest()` e rodam direto:

```bash
python src/pulso.py --selftest
python src/ws_feed.py --selftest
python src/ccxt_relogio.py --selftest
python src/taxas_corretora.py --selftest
```

`pulso.py` e `ws_feed.py` passam sem credencial nenhuma. `ccxt_relogio.py` e
`taxas_corretora.py` precisam de chave de leitura para exercitar o caminho completo.

Sem `--selftest`, cada arquivo faz algo útil: `pulso.py` imprime o estado de todos os
componentes, `taxas_corretora.py` coleta e grava as taxas vivas, e `ws_feed.py --test 30`
conecta de verdade e mede a latência do feed.

---

## Escopo

Este é um **recorte** de um sistema maior de arbitragem, publicado como amostra de engenharia.

O que está aqui: infraestrutura, confiabilidade e integração com exchange.
O que não está: lógica de decisão, parâmetros calibrados e estratégia de negociação.

A separação é deliberada e vale explicar, porque é a decisão de projeto que torna este repositório possível: os módulos de confiabilidade **não conhecem** a estratégia. Eles resolvem "o relógio está certo?", "este processo está trabalhando?", "qual a taxa real?" — perguntas que existem em qualquer sistema que fale com exchange. É por isso que dá para publicá-los isoladamente e por isso que eles são reaproveitáveis.

## Segurança

Nenhuma credencial acompanha este repositório. `taxas_corretora.py` opera em modo somente leitura e nunca envia ordem.

Se for adaptar para seu uso: mantenha chaves em variável de ambiente ou arquivo fora do controle de versão, e confira o `.gitignore` **antes** do primeiro commit. Chave publicada em repositório público é varrida por bots automatizados em minutos — e o `.gitignore` não protege arquivo enviado pela interface web do GitHub, apenas o que passa por `git add`.

## Licença

MIT — veja [LICENSE](LICENSE).
