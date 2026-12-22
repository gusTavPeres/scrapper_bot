# Monitor OLX

Bot que monitora buscas na OLX, avalia cada anúncio por regras (sem LLM, sem
navegador) e avisa no Telegram quando aparece uma oportunidade.

- **Raspagem:** HTTP com TLS de Chrome (`curl_cffi`) lendo o payload RSC do
  Next.js da OLX (~3x menor que o HTML; o HTML é a reserva). Cada busca roda
  sem parar: a cada intervalo lê só as novidades (por data) e 1x/dia relê tudo;
  uma busca por vez, espaçadas (nunca em rajada: isso rende bloqueio da OLX)
  (é assim que detecta anúncio expirado). ~0,1 s de CPU e ~75 MB de RAM; se a
  RAM subir 5 MB, o log anota ("RAM subiu") p/ achar o evento que causou; acima
  de 200 MB o processo se reinicia sozinho (systemd/compose sobem de novo).
- **Avaliação** (`avaliador.py`): identidade do produto (modelo, sufixo Ti/Super,
  PC montado, acessório, lista de modelos, troca), regras do usuário
  ("sem X", "só com X", "prefiro X"), problemas por gravidade (leve / moderado /
  grave), golpe, preço vs. o teto do usuário ou a mediana de anúncios comparáveis,
  e um classificador que aprende com os 👍/👎 dos alertas (só passa a opinar com
  12 marcações, 4 de cada lado, e ignora especificação do produto). Busca com teto: 1x/dia
  o bot lê a busca SEM o teto e guarda a mediana do mercado (por memória: 8 GB e
  16 GB são mercados diferentes); dentro do teto só é 🟢 o que está 20%+ abaixo
  dela (pechincha), e metade do mercado é tratado como suspeito. **Até 10% acima
  do teto** o anúncio também é coletado, avaliado e avisado pelos mesmos
  critérios, com nota pior por ser mais caro (−1 até 5% acima, −2 de 5% a 10%) e
  o aviso "⬆️ N% acima do seu teto" no alerta e no painel; mais que isso fica de
  fora. Em imóvel a conta é sobre o custo total do mês.
- **Alertas:** 🟢 COMPRAR (produto certo, sem problema, preço bom), 🟡 VALE
  NEGOCIAR (o preço compensa uma ressalva, inclusive estar até 10% acima do
  teto), ⚠️ PECHINCHA SUSPEITA (40%+ abaixo do mercado com contato fora
  da OLX, pressa ou descrição curta, ou metade do mercado: padrão comum de golpe)
  e 💸 queda de preço /
  entrou no teto. Só depois de ler a
  descrição, e no máximo 5 por busca a cada rodada (o resto fica no `/top`).
  Anúncio republicado pelo vendedor não repete o alerta (parecido demais para
  ter certeza vem com o aviso); vendedor em série também não (mesma descrição ao
  mesmo preço em qualquer bairro, ou o 3º anúncio no mesmo bairro e preço);
  anúncio só de troca não alerta. Bloqueio da OLX
  pausa todas as buscas (15 min; 30 e depois 60 se o bloqueio se repete, de volta
  a 15 na primeira leitura boa) e só vira aviso depois de 1 h sem conseguir ler;
  Telegram fora do ar não perde alerta (sai quando ele volta).
- **Imóveis para alugar** (`/addaluguel`, ou tipo "Imóvel" no painel): cidade e
  bairro vão na URL da OLX; quartos, vagas, área e tipo (apartamento, casa,
  quarto) filtram pela ficha do anúncio. O teto vale para o **custo total do
  mês** (aluguel + condomínio + IPTU; IPTU anual digitado no campo mensal é
  dividido por 12, "condomínio incluso" é lido da descrição). Cada anúncio é
  comparado com os outros que cabem no mesmo filtro: mesmo bairro, nº de quartos
  e tamanho parecido. `perto=latitude,longitude raio=8` limita a um raio, medido pelo CEP da
  página do anúncio. As coordenadas de cada CEP e bairro vêm do cadastro de
  endereços do Censo 2022 do IBGE (1 arquivo por cidade, baixado 1x; um serviço
  de CEP e o OpenStreetMap cobrem o que faltar). Como o local do anúncio é só o
  CEP que o anunciante digitou, o bot confere com o texto: se título ou
  descrição dizem outra cidade o anúncio sai, e se citam outro bairro a
  distância conta o mais longe dos dois e o alerta avisa.
  O estoque do 1º scan não vira alerta (fica no `/top`): só o que for anunciado
  depois. A nota mede o quanto a moradia vale dentro do filtro, não só o preço:
  distância do ponto de referência, custo por m² entre os comparáveis,
  novo/reformado, mobília (ser dos mais baratos não soma nota quando há teto;
  ser dos mais caros desconta); barracão, lote dividido, kitnet em busca
  de 2+ quartos e restrição de morador ("só moças", "só 1 pessoa") descem a nota.
  Com teto, todo anúncio novo que cabe no filtro (ou passa até 10% do teto no
  total) avisa: 🟢 BOA OPÇÃO (nota 8+),
  🏠 NOVO NO SEU FILTRO ou ⚠️ BARATO DEMAIS (golpe clássico de aluguel). Sem
  conseguir medir a distância num filtro com raio, o anúncio aparece no painel
  mas não avisa. Temporada/diária, ponto comercial, quarto em moradia coletiva e
  quem "procura imóvel" ficam de fora; as regras livres valem ("só mobiliado",
  "sem fiador", "prefiro varanda"). `negocio=venda` faz o mesmo para imóveis à
  venda.
- **Mudança de formato da OLX não passa em silêncio:** cada página é conferida
  com o total de anúncios que a própria OLX declara, e 1x/dia uma busca ampla
  confere preço, data, foto, ordem por data e descrição. Se algo quebrar, o
  aviso chega no Telegram.
- **Qualquer categoria e estado:** a busca da OLX alcança tudo (eletrônicos,
  carros, motos, imóveis, barcos...). Termo amplo mistura categorias ("civic" traz
  carros e peças): o resumo do 1º scan lista as categorias e o `/categorias`
  filtra. Veículos comparam preço com o mesmo ano; imóveis separam venda e aluguel.

## Instalar

Requisitos: Python 3.10+ (ou Docker). Telegram é opcional, mas é por onde chegam os alertas.

**Linux / macOS**
```bash
./setup.sh             # venv, dependências, .env (senha do painel gerada) e testes
nano .env              # TELEGRAM_TOKEN do @BotFather
./run.sh               # painel em http://localhost:8080 (usuário/senha no .env)
./setup.sh --servico   # opcional, Linux: serviço systemd (bot_web@$USER) + rotação de log
```

**Docker (qualquer sistema, inclusive Windows)**
```bash
cp .env.example .env   # defina BOT_PASS e TELEGRAM_TOKEN
docker compose up -d   # painel em http://localhost:8080; banco no volume "dados"
```

**Windows sem Docker**
```bat
py -m venv venv
venv\Scripts\pip install -r requirements.txt
copy .env.example .env
REM edite o .env: BOT_PASS (obrigatória) e TELEGRAM_TOKEN
venv\Scripts\python main.py
```

**Telegram:** crie o bot com o @BotFather, ponha o token em `TELEGRAM_TOKEN` e
inicie o programa. Sem `TELEGRAM_CHAT_ID`, mande qualquer mensagem ao bot: ele
responde com o seu chat id. Coloque-o no `.env` e reinicie.

**Imóveis num segundo chat (opcional):** com `TELEGRAM_CHAT_ID_IMOVEIS`, alertas, quedas de
preço e resumos das buscas de imóvel vão só para esse chat, que também só enxerga e
comanda as buscas de imóvel (`/buscas`, `/top`, `/addaluguel`, `/pausar`...); o chat
principal fica com produtos e carros e com os avisos de operação. Para descobrir o id:
a pessoa manda `/start` ao bot e ele responde com o chat id dela. O painel continua
mostrando tudo, em abas por modalidade.

## Usar

Telegram: `/add rtx 5060 max=1.900`, `/add rtx 3090 com defeito`,
`/addcarro linea ano=2011-2016 estado=sp`,
`/addaluguel estado=sp cidade=campinas bairro=centro,cambui quartos=2 vagas=1 max=3000 obs= aceita pet`,
`/buscas`, `/top`, `/categorias <id>`,
`/scan <id>`, `/pausar <id>`, `/del <id> sim`, `/help`.
`/metricas <id>` mostra a tendência de preço e oferta da busca.
O painel web faz o mesmo e mostra o detalhe de cada avaliação. Ele tem três
telas, cada uma com endereço próprio: **Achados** (os anúncios no ar que valem
a pena, de todas as buscas da modalidade, com procura por texto, filtro por
categoria da OLX e 👍/👎 no próprio cartão), **Buscas** (cada busca, com os
números do dia, gráficos, abas por veredito e os anúncios que saíram do ar) e
**Métricas** (a foto diária de cada busca, em tabela ordenável, com a variação
em 7 dias). Funciona no celular e segue o tema claro ou escuro do sistema.
Produtos, carros e imóveis ficam separados: abas no painel, blocos no `/buscas`
e no `/top`, e o alerta de imóvel começa com "🏠 ALUGUEL".

**Vários nomes** (`rtx 3060 ti | rtx 3060ti`, até 4): a OLX casa a palavra
inteira, então "3060ti" não acha "3060 ti". A busca lê cada nome, junta os
anúncios sem repetir e avisa uma vez só, com o nome da busca. Um nome curto na
lista (`7800x3d | ryzen 7800x3d | r7 7800x3d`) vira a única consulta, e os
completos ajudam a conferir o modelo.

**Teto automático** (painel, ou `/add … abaixo=22 limite=7000`): o teto passa a
ser N% abaixo da mediana medida todo dia, andando no máximo 10% por dia. Com
menos de 5 anúncios comparáveis ele fica como está. **Avisar no teto**
(`avisar=teto`): alerta tudo que cabe no teto, sem exigir preço de pechincha.

**Vendedor**: o alerta mostra o histórico público de quem anuncia (vendas pela
Garantia da OLX, canceladas, nota, anúncios no ar). Só informa, não muda a nota.

**Consultas repetidas**: buscas que perguntam o mesmo à OLX e só diferem no teto
ou na conferência (memória de 16/32/64 GB, placa boa e com defeito) dividem uma
leitura.

**Memória RAM** (termo com DDR ou SODIMM, ex.: `memoria ddr5 notebook 32gb`): a
capacidade vale pelo TOTAL do anúncio, com kits entendidos ("32GB (2x16GB)",
"2x16gb", "16 GB x 2", "8+8", "2 pentes de 8gb"); a OLX é consultada sem a
capacidade, porque kit que só escreve "2x16gb" sumia da busca por "32gb". Título
com várias capacidades, memória de desktop (pelo texto ou pelo campo
"Compatibilidade" da OLX) e DDR de outra geração (também pela velocidade:
5600 MHz é DDR5) ficam fora. Com `filtros_extra` `{"pente_min": 16}` (API/painel),
kit de pentes menores que 16 GB sai, inclusive quando só a descrição diz.

## O que fica guardado

Além dos anúncios e das avaliações, o banco (SQLite, `data/bot.db`) guarda:

- **Foto diária de cada busca**, numa tabela por modalidade, porque as métricas
  são diferentes. Produto e carro (`metricas_produto`): mediana do mercado,
  mediana e mínimo do que o filtro coletou, quantos cabem no teto, a maior
  pechincha, com envio, particulares. Imóvel (`metricas_imovel`): custo total
  mediano e faixa 25–75%, R$/m², área e distância medianas, quantos cabem no
  teto e os 10 bairros com mais anúncios. Em comum: ativos, novos, saídos do ar,
  alertas, boas opções e há quantos dias os anúncios estão no ar. Ficam 2 anos.
  Busca sem varredura há 2 dias (pausada ou com erro) fica sem foto no dia.
- **Ficha do imóvel** (`imoveis`): custo total, condomínio, IPTU, área, quartos,
  vagas, R$/m², distância e bairro em colunas, preenchidas na avaliação.
- **Anúncios encerrados** (`encerrados`): de cada anúncio que valia a pena e saiu
  do ar, preço inicial e final, quantas vezes mudou de preço, dias no ar, nota e se foi
  alertado (mais a variante do produto ou a ficha do imóvel). Ficam 400 dias.

**Anúncio removido da OLX some do painel.** A listagem da OLX só diz "não
apareceu" (e as páginas do fundo só são relidas na varredura completa diária),
então o bot confere pelo cabeçalho da página (HEAD, sem baixar nada): 410 =
removido. Ele confere quem não apareceu na última varredura completa e as boas
opções sem prova de vida há 6 h, até 30 por volta. Removido confirmado vira só
uma linha em `encerrados` e sai do banco; se a listagem (que demora a se
atualizar) ainda o trouxer, ele não volta como novo. Antes de apagar, o bot
confere um anúncio sabidamente no ar: se ele também der 410, não apaga nada.
Anúncio que só sumiu da busca há 2 dias, mas cuja página ainda existe, sai da
lista de disponíveis e fica na caixa "sumiram da busca".

## Arquitetura

Só a biblioteca padrão do Python e o `curl_cffi` (HTTP com TLS de Chrome), sem
framework. Um processo, código síncrono, uma thread para cada trabalho:

| Módulo | O que faz |
|---|---|
| `main.py` | Entrada: lê o `.env`, inicia o banco, sobe o painel e os dois laços, vigia e encerra |
| `monitor.py` | O laço das buscas: uma busca por volta, descrições, mercado, conferência dos anúncios no ar, quedas de preço, pausa por bloqueio, vigia de RAM |
| `olx.py` | Leitura da OLX: sessão HTTP, URL e filtros da busca, payload RSC/HTML, descrição, CEP, checagem diária do formato |
| `geo.py` | Raio de imóvel: coordenadas de CEP e bairro (IBGE, serviço de CEP, OpenStreetMap) |
| `avaliador.py` | As regras: identidade, problemas, golpe, preço, classificador, fila de avaliação, métricas |
| `telegram.py` | Telegram: envio dos alertas e comandos (long-poll), numa sessão HTTP só |
| `painel.py` | API e arquivos do painel (`http.server`) |
| `validacao.py` | Validação das buscas, a mesma para o painel e para o Telegram |
| `banco.py` | Camada de dados (SQLite) |
| `espera.py` | A espera única do programa, o pedido de saída e o prazo por busca |
| `xianyu.py` | Buscas no Xianyu (goofish.com): só preço em ¥, com a sessão do Firefox de quem roda o bot; comando `/xy` |

As threads: a do monitor, a do Telegram, uma por conexão do painel e a principal,
que fica de cão de guarda (45 min sem o monitor dar sinal de vida = o processo se
reinicia). Toda espera passa por `espera.dormir()`, que acaba na hora quando chega
um SIGTERM ou Ctrl+C: o programa fecha o painel, dá 2 s para as threads saírem e
termina com código 0. Cada busca tem 15 min de prazo, conferido antes de cada
requisição à OLX; a que estoura fica marcada com erro e a próxima segue.

## Segurança

O painel usa HTTP Basic **sem HTTPS**: ok em casa/VPN. Para expor na internet,
coloque um proxy reverso com HTTPS na frente (ou use `HOST=127.0.0.1` no `.env`
para aceitar só conexões da própria máquina). Segredos ficam só no `.env`
(ignorado pelo git).

## Testes

```bash
./venv/bin/python test_offline.py      # 166 testes de regressão (não usam rede nem o banco real)
./venv/bin/python test_live_olx.py     # canário contra a OLX real (layout, RSC, ordem, aluguel)
```
