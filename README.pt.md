<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/yeer0s/datacenter-data-remover-europe/main/docs/images/datacenter-wide-dark-1k.svg">
    <img alt="Datacenter Data remover Europe" src="https://raw.githubusercontent.com/yeer0s/datacenter-data-remover-europe/main/docs/images/datacenter-wide-light-1k.svg" width=55%>
  </picture>
</p>

<p align="center">
  <a href="https://github.com/yeer0s/datacenter-data-remover-europe/actions/workflows/tests.yml"><img src="https://github.com/yeer0s/datacenter-data-remover-europe/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT"></a>
  <img src="https://img.shields.io/badge/deps-stdlib%20only-00a8a8" alt="no dependencies">
  <img src="https://img.shields.io/badge/GDPR-art.%2015%20%C2%B7%2017%20%C2%B7%2021-orange" alt="GDPR">
  <a href="https://mowei.pt"><img src="https://img.shields.io/badge/by-mowei.pt-111111" alt="mowei.pt"></a>
  <a href="https://buymeacoffee.com/letsmoweis"><img src="https://img.shields.io/badge/%E2%98%95-buy%20me%20a%20coffee-FFDD00" alt="Buy me a coffee"></a>
  <a href="https://ko-fi.com/letsmowei"><img src="https://img.shields.io/badge/ko--fi-support-FF5E5B" alt="Ko-fi"></a>
</p>

<h3 align="center">
  Os seus dados estão em corretores que nunca conheceu.<br>
  Pergunte-lhes o que guardam. Peça-lhes que parem.<br>
  A partir do seu próprio email, com cada decisão nas suas mãos.
</h3>

<p align="center">
  <b>Uma rotina RGPD local para remover os seus dados de corretores de dados na UE/EEE, para agentes de IA e modelos locais.</b><br>
  Cartas de acesso, apagamento e oposição · prazos · recibos encadeados por hash ·<br>
  pacotes de queixa que é você a apresentar · só biblioteca padrão.<br>
  <sub><a href="README.md">🇬🇧 Read in English</a></sub>
</p>

> **Pré-lançamento (v0.4.1). Ainda não serve para uma caixa de correio real. Nunca foi testado com uma caixa de correio real.** Os defeitos em aberto estão em [Problemas conhecidos nesta versão](#problemas-conhecidos-nesta-versão).

---

:fire: ***Novidades*** :fire:

- **[Dez 2026]** v0.4.1 (pré-lançamento) — o programa já não procura o nome de rede do computador antes de enviar, e uma correção numa ferramenta de teste; 31 pontos em aberto listados, cada um com o que fazer ([changelog](CHANGELOG.md))
- **[Dez 2026]** v0.4.0 (pré-lançamento) — uma resposta corrigida põe o caso em pausa, uma carta recusada fica visível como tarefa, cada pedido tem o seu próprio lembrete; 29 pontos em aberto listados, cada um com o que fazer ([changelog](CHANGELOG.md))
- **[Dez 2026]** v0.3.1 (pré-lançamento) — correções para os catorze defeitos listados na v0.3.0, dezanove pontos em aberto listados ([changelog](CHANGELOG.md))
- **[Dez 2026]** v0.3.0 (pré-lançamento) — o agente não vê texto de corretores, simulações em cópia descartável, uma só função de prazos, catorze defeitos conhecidos listados ([changelog](CHANGELOG.md))
- **[Dez 2026]** v0.2.1 — bloco "Problemas conhecidos", `incidents list` só para pessoas, correção de CI ([changelog](CHANGELOG.md))
- **[Dez 2026]** v0.2.0 — grupos de corretores, apagamento só em rascunho, `adchoices`, `scheduler-setup`
- **[Dez 2026]** v0.1.1 — documentação reforçada após revisão adversarial
- **[Dez 2026]** v0.1.0 — primeira versão pública

---

## Os seus dados pessoais não são da conta de um corretor

Empresas de pesquisa de pessoas e de listas de marketing guardam o seu nome, moradas e hábitos. O RGPD dá-lhe o direito de perguntar o que guardam (art. 15.º), de pedir o apagamento (art. 17.º) e de se opor (art. 21.º). Fazê-lo à mão para centenas de empresas é a razão por que quase ninguém o faz.

**Esta ferramenta trata da papelada e deixa todas as decisões consigo.** O nome do repositório é a formulação do autor; o que remove são dados em poder de **corretores de dados**, não de centros de dados.

- **Uma pessoa, uma caixa de correio.** As cartas saem do seu próprio email dedicado. A resposta de um corretor volta para si.
- **Acesso primeiro.** A primeira carta é um pedido de acesso (art. 15.º): a "análise de exposição" lícita. Apagamento e oposição seguem do que vier de volta.
- **Atenta aos prazos.** Controla o prazo de um mês do art. 12.º, n.º 3, envia um lembrete e prepara um pacote de queixa para a sua autoridade (a CNPD em Portugal e as restantes em `data/authorities.json`). **É você** que a apresenta.
- **Recibos.** Cada mensagem fica numa base SQLite local encadeada por hash.

## Instalar

```bash
git clone https://github.com/yeer0s/datacenter-data-remover-europe.git
cp -r datacenter-data-remover-europe ~/.claude/skills/eu-broker-rights     # Claude Code / Claude Desktop
cd datacenter-data-remover-europe
python -m brokerrights init
```

Sem `pip install`. Python 3.11+ e biblioteca padrão, nada mais. **Usa um modelo local?** Dê-lhe `docs/PIPELINE.md` (em inglês). **Um modelo não deve correr os comandos reservados a humanos.**

## Verifique tudo você mesmo

```bash
python -m unittest discover -s tests -t .
python tools/e2e_dryrun.py
python tools/leakcheck.py
python tools/skill_lint.py
```

## Porquê confiar

- **Nunca envia sem o seu consentimento escrito.** `subject add`, `consent` e `samples approve` só correm num terminal, por uma pessoa.
- **Nunca resolve CAPTCHAs, nunca submete formulários, nunca faz scraping.** Um formulário passa a ser uma tarefa para si.
- **Nunca envia documento de identificação, data de nascimento, morada ou telefone.**
- **Nunca abre ligações de respostas de corretores.** O texto do corretor é tratado como não fiável.
- **Nunca apresenta uma queixa por si.**
- **Dito com rigor:** os controlos travam erros e texto injetado, não um processo hostil a correr com o seu utilizador. Ver [SECURITY.md](SECURITY.md).

Âmbito: residentes na UE/EEE, uma pessoa por pasta. 1 258 registos de corretores, em grupos: **167 `eu`** (sempre ativo), **83 `international`** (GB, CH; desligado por omissão) e 1 008 sem país (de fora até lhes dar um país com `brokers include <id> --country <CC>`); o âmbito aplica-se a pedidos novos, os casos abertos continuam. Cartas em PT, EN, DE, ES, FR, IT e NL.

**O apagamento pode ficar só em rascunho.** Com `draft_erasure_on_silence = true`, a carta de apagamento a um corretor silencioso é escrita em `outbox/drafts/` e só segue depois de correr `cases release-erasure`.

**Cookies de publicidade, à parte.** `python -m brokerrights adchoices` é um passo guiado, só para humanos, no portal de opt-out da EDAA. Define um cookie de preferência **num só navegador, num só dispositivo**, não contacta nenhum corretor e **não é um pedido de apagamento RGPD**.

## Problemas conhecidos nesta versão

**Pré-lançamento (v0.4.1). Ainda não serve para uma caixa de correio real. Nunca foi testado com uma caixa de correio real.** Continuam em aberto, dos mais graves para os menos graves. Confirme cada pacote de queixa com as suas próprias cartas antes de o apresentar.

- **Grave.** Um pacote de queixa `silence_erasure` pode dizer que um pedido teve resposta dentro do prazo quando não teve. Acontece depois de uma resposta «mudámos de morada», quando uma execução é interrompida enquanto envia a carta para a nova morada: ninguém sabe se essa carta saiu, o pacote não a indica como enviada e, mesmo assim, diz que foi registada uma resposta a ela dentro do prazo (a resposta era à sua primeira carta). O que fazer: antes de apresentar um pacote, apague cada frase sobre uma carta que esse mesmo pacote não indica como enviada, a menos que saiba que essa carta saiu. `cases show REF` mostra essa carta como `send_unknown`, e `tasks list` tem uma tarefa `unknown_outcome` aberta para ela.
- **Grave.** Se um corretor pedir identificação uma segunda vez e a resposta do programa ao primeiro pedido nunca tiver saído, o programa constrói na mesma um pacote de queixa de identificação, e a respetiva tarefa diz «after our reply» (após a nossa resposta). O que fazer: apresente esse pacote só se `cases show REF` disser `id_wall_reply sent`; não o apresente se disser `cancelled`, `failed` ou `bounced`.
- **Grave.** Se rever tarde uma recusa e depois fechar o caso à mão antes da execução seguinte, fica pronto um pacote de queixa com uma frase falsa a dizer que o corretor não respondeu. O que fazer: não apresente esse pacote.
- **Grave.** Uma revisão tardia de uma resposta `no_data` ou `erasure_confirmed` que chegou antes de a carta de apagamento ter saído pode deixar um pacote `silence_erasure` pronto e uma tarefa de apresentação aberta no caso que essa revisão depois fecha. O que fazer: `complaint list` mostra esse pacote como `ready` num caso fechado; não o apresente.
- **Grave.** Uma resposta revista tarde pode deixar um pacote de queixa diferente, ou uma data de lembrete diferente, da mesma resposta revista quando chegou: um pacote que a revisão à chegada não deixaria, ou o contrário. O que fazer: não se conhece nenhuma solução depois de acontecer. Para o evitar, responda a cada tarefa `review_reply` logo que abra (`tasks list`); com a revisão à chegada a diferença não surge.
- **Grave.** Se os dois prazos «sem resposta» de um caso terminarem na mesma execução, ou se a construção de um pacote de queixa falhar perto deles, um dos dois pode nunca chegar a ter pacote nem tarefa, também em Portugal. Acrescentar depois uma entrada de autoridade não o recupera. O que fazer: compare os prazos falhados em `cases show REF` com `complaint list` e escreva você mesmo a queixa em falta.
- **Grave.** Se o servidor de correio rejeitar uma carta e escrever uma segunda carta a partir da tarefa `dead_address` (`tasks letter`) antes de corrigir o endereço de email, essa carta vai para o mesmo endereço e volta a ser rejeitada. Cada rejeição conta como devolução e, quando mais de 1 em cada 5 das últimas 20 cartas foi devolvida (com pelo menos 10 contadas), o programa para todos os envios, para todos os corretores: `health` mostra H014 e as execuções terminam com o código de saída 20. O que fazer: corrija primeiro o endereço com `brokers set-contact BROKER_ID --email ADDRESS --evidence-url URL` (só uma pessoa) e depois escreva a carta. Se os envios já pararam, corrija o endereço de cada corretor cuja carta foi devolvida e depois corra `resume` (só uma pessoa); até lá nada é enviado.
- **Grave.** Se cancelar a resposta do programa a um pedido de identificação, ou dispensar a tarefa de identificação (`tasks dismiss`), essa data de resposta fica suspensa para sempre, e não se segue nenhum lembrete nem nenhum pacote de queixa. O alerta de saúde H024 indica-a. O que fazer: não se conhece nenhuma solução; acompanhe esse caso à mão.
- **Grave.** Se corrigir a classe de uma resposta que o programa já tratou (com `classify set`, ou respondendo à tarefa de revisão com outra classe), o caso fica em pausa para sempre: não se segue nenhuma carta nem nenhum pacote, mesmo depois de fechar a tarefa de pausa. A correção em si não aplica nada (por exemplo, uma prorrogação ou um pedido de mais informação), e as datas já registadas mantêm os valores antigos. O que fazer: não se conhece nenhuma solução; acompanhe esse caso à mão.
- **Grave.** Depois de uma resposta «mudámos de morada», pode sair uma carta a mais para a nova morada mesmo que o corretor já tivesse respondido à sua primeira carta, e pode seguir-se um lembrete. O prazo legal não se desloca. O que fazer: não se conhece nenhuma solução.
- **Grave.** Se cancelar uma primeira carta que ainda não tinha sido enviada e depois concluir a respetiva tarefa, o caso fica aberto sem nada lá dentro, e nada o avisa. O que fazer: feche o caso com `cases close REF --reason TEXT`.
- **Menor.** Se o seu próprio fornecedor de correio recusar o cumprimento que o programa envia ao ligar-se (o endereço da sua ponta da ligação, por exemplo `[192.0.2.10]`, ou `[127.0.0.1]` quando esse endereço não pode ser lido), nada é enviado, mas o programa não lhe diz que o cumprimento foi recusado: não verifica a resposta do fornecedor a esse cumprimento. Com `smtp_security` definido como `starttls`, cada execução real para normalmente no passo de envio com o código de saída 40 e um erro que começa por `STARTTLS failed:` e diz que o servidor não suporta STARTTLS; a carta volta a `drafted`, por isso o mesmo acontece em cada execução, e não ocupa lugar no limite diário. Cada uma dessas execuções soma ainda uma tentativa à carta em que parou, por isso, depois de duas ou mais dessas execuções, quando o envio voltar a funcionar, uma única falha temporária dessa carta deixa-a `failed` de vez (a respetiva tarefa diz então 3 tentativas, embora só uma tenha chegado ao servidor). Com `smtp_security` definido como `ssl`, cada carta falha com `tempfail 0` (o programa desiste do início de sessão com o erro `SMTP AUTH extension not supported by server`) e gasta uma das suas três tentativas e um lugar no limite diário; depois da terceira execução fica `failed` de vez, com uma tarefa `dead_address` que diz «tempfail 0 on every one of 3 attempts» (tempfail 0 em cada uma das 3 tentativas), como se o endereço do corretor estivesse errado. Alguns fornecedores aceitam o cumprimento e recusam depois cada carta: nesse caso, cada carta fica `bounced` de vez, com uma tarefa `dead_address` que diz que o servidor de correio rejeitou a carta, e conta como devolução, por isso os envios podem parar com H014. O que fazer: se todas as cartas falharem assim com a configuração de correio certa, corra `stop` (põe em pausa todas as ações externas) para não se gastarem mais tentativas, e pergunte ao seu fornecedor de correio se recusa esse cumprimento; envie através de um fornecedor que o aceite e depois corra `resume` (só uma pessoa). Não altere o endereço de um corretor por causa destas tarefas `dead_address`, mesmo que os envios tenham parado com H014 (o ponto sobre o H014, acima, diz para corrigir os endereços; aqui estão certos); para uma carta que já esteja `failed` ou `bounced`, siga o ponto seguinte.
- **Menor.** Uma carta que o servidor de correio do corretor recusou (três falhas temporárias, ou uma rejeição definitiva) nunca volta a ser enviada, nem depois de corrigir o endereço. Uma tarefa `dead_address` aberta di-lo, e só pode ser fechada enquanto outra coisa ainda acompanhar o caso (outra carta à espera, ou uma data do caso que ainda possa trazer um lembrete ou um pacote). O que fazer: se outra coisa acompanhar o caso, feche a tarefa com `tasks done` e o caso continua. Se não, trate primeiro as outras tarefas abertas desse caso que a recusa indica, se houver (por exemplo, responder a uma tarefa `more_info` faz voltar a correr a data suspensa). Depois deixe correr a execução real seguinte do programa (`auto --send`, ou a execução diária agendada), depois de corrigir o que `health` mostra que trava uma execução antes do passo de acompanhamento (H014: o ficheiro KILL existe; H004: não há consentimento válido; H005: a palavra-passe do correio não está definida; H015: os modelos mudaram desde a última revisão das amostras; H022: não há prova do agendador; ou um alerta de erro); se o relatório da última execução indicar um passo falhado, corrija também a causa, se puder (ver o ponto seguinte); depois tente de novo `tasks done`: uma tarefa que acabou de tratar pode deixar um pacote de queixa ou uma carta que só essa execução prepara, e então a tarefa fecha. Uma execução sem `--send` não conta. Não feche o caso enquanto a própria recusa não indicar `cases close` (nenhuma outra frase da recusa lhe diz para fechar): o programa só o indica quando os seus próprios registos mostram uma execução real que chegou ao passo de acompanhamento depois da última alteração do caso, sem nada que ainda o acompanhe. Se a recusa disser que a execução não conseguiu construir o pacote de queixa a que o caso tem direito, corrija a causa indicada no relatório da execução e no registo, e deixe a execução real seguinte construí-lo; não feche o caso. Quando a recusa indicar `cases close`, escreva você mesmo ao corretor, corra `cases close REF --reason TEXT` (um caso fechado não pode voltar a ser aberto) e depois feche a tarefa.
- **Menor.** A recusa de uma tarefa `dead_address`, o alerta de saúde H009 e os documentos de referência (`reference/TROUBLESHOOTING.md`, `reference/OPERATIONS.md`) dizem para confirmar que o relatório da última execução não indica nenhum passo falhado antes de tentar de novo a tarefa. Isso não é uma condição do programa, e a maior parte dos passos falhados não retém a tarefa: só a retém um passo de acompanhamento falhado, um passo `classify` falhado que deixe por ler uma resposta desse caso, ou um passo que tenha parado a execução antes do passo de acompanhamento; um passo posterior falhado (por exemplo `refresh` ou `pages`) não a retém. O que fazer: se o relatório indicar um passo falhado, corrija a causa, se puder, mas tente de novo `tasks done` depois da execução real seguinte em qualquer caso, e siga o que a recusa disser então.
- **Menor.** Se a tarefa de uma carta que o servidor de correio recusou já tiver sido fechada com uma versão anterior do programa, o caso fica sem prazo, sem carta e sem tarefa. O que fazer: `cases show REF` mostra a carta como falhada (por exemplo `access failed`); escreva você mesmo ao corretor, ou feche o caso com `cases close REF --reason TEXT`.
- **Menor.** Se uma carta foi recusada três vezes antes de corrigir a classe de uma resposta, o caso em pausa pode manter a fase `erasure_queued`, ou uma data suspensa que nada retoma, e a nota de pausa não diz que a carta nunca saiu. O que fazer: não se conhece nenhuma solução.
- **Menor.** Num caso em pausa, um novo pedido de mais informação ou de identificação do corretor continua a suspender a data de resposta e, quando responde, a data registada avança para mais tarde. O programa não guarda uma cópia da data legal sem avanço, e uma nota de pausa escrita antes pode indicar a data antiga. O que fazer: não se conhece nenhuma solução; calcule você mesmo a data legal a partir da data do seu pedido.
- **Menor.** Se o corretor pedir mais dados duas vezes antes de responder, há uma só tarefa para os dois pedidos, e concluí-la retoma a data dos dois. O que fazer: não se conhece nenhuma solução.
- **Menor.** Se declinar um pedido de mais informação de um corretor (`tasks done ID --outcome declined` na tarefa `more_info`), o programa continua com o seu pedido, como na v0.3.1: a execução seguinte retoma a data suspensa a partir do dia em que declinou, o lembrete sai quando essa data expira e, se o corretor continuar em silêncio depois do lembrete, a carta de apagamento fica à espera de envio (ou é preparada como rascunho, se a configuração pedir rascunhos). O que fazer: se não os quiser, feche o caso com `cases close REF --reason TEXT` (só uma pessoa): cancela todas as cartas do caso ainda por enviar, e nenhuma carta nova é planeada num caso fechado. Um caso fechado não pode voltar a ser aberto e não recebe mais nenhum pacote de queixa; por isso, deixe primeiro correr a execução real seguinte e só feche o caso quando `complaint list` mostrar o pacote de queixa que essa decisão torna devido. Se não o mostrar, procure em `tasks list` uma tarefa `complaint_filing` do caso que diga que não há uma entrada de autoridade verificada para o país (acrescente primeiro a entrada em `data/authorities.json`, a partir do site da própria autoridade) ou, no relatório da execução, o aviso `complaint pack for REF failed` (corrija a causa, que o registo do programa indica), e deixe a execução real seguinte construí-lo. Se o caso tiver uma tarefa `dead_address` recusada, feche o caso só quando essa recusa indicar `cases close`.
- **Menor.** Num caso em pausa, uma segunda correção cancela também uma carta por enviar que pediu à mão; `cases show REF` indica-a como cancelada. O que fazer: não se conhece nenhuma solução.
- **Menor.** A nota de pausa pode atribuir à resposta errada uma carta ou uma suspensão e, depois de responder `not_sent`, diz «plan one by hand», embora nenhum comando o faça. O que fazer: confie em `cases show REF`, que indica cada carta cancelada, e não nessa frase.
- **Menor.** Uma recusa cuja classe corrija para outra mantém o seu pacote de queixa de recusa. O que fazer: não apresente esse pacote.
- **Menor.** Depois de corrigir a classe de uma resposta, a tarefa de revisão que ela abriu pode ficar aberta. O que fazer: não se conhece nenhuma solução.
- **Menor.** Um caso fechado nunca volta a abrir, por isso, se corrigir a classe da resposta que o fechou (por exemplo para «acknowledged»), o caso continua fechado; a nova análise anual abre uma nova ronda. O que fazer: não se conhece nenhuma solução; acompanhe esse caso à mão até lá.
- **Menor.** Quando o servidor de correio rejeita a carta de apagamento, ou ela falha três vezes por erro temporário e fecha a respetiva tarefa enquanto outra data do caso ainda corre, a fase do caso continua a dizer `erasure_queued`, embora nenhuma carta de apagamento esteja à espera. O que fazer: `cases show REF` indica a carta como `bounced` ou `failed`; escreva você mesmo ao corretor, ou feche o caso com `cases close REF --reason TEXT`, mas fechá-lo também põe fim ao que essa outra data ainda traria (o lembrete ou o pacote de queixa). Para corrigir a fase sem fechar o caso, corra `cases cancel-pending REF` (só uma pessoa): repõe a fase `access_sent`, mas cancela todas as cartas por enviar do caso e o programa não volta a enviar essa carta; por isso, use-o só quando `cases show REF` não indicar nenhuma carta por enviar que ainda queira, e escreva você mesmo ao corretor.
- **Menor.** Se fechar a tarefa de uma carta de apagamento devolvida enquanto outra carta do caso ainda está à espera, o programa continua (um lembrete, uma nova carta de apagamento, pacotes de silêncio, tarefas de apresentação), mas não fica nenhuma tarefa para a carta devolvida. O que fazer: `cases show REF` indica-a como `bounced`. Não se conhece nenhuma solução.
- **Menor.** O alerta de saúde H024 diz que uma data suspensa tem «no open task to answer it» (nenhuma tarefa aberta que lhe responda), enquanto está aberta uma tarefa `dead_address` para uma resposta de identificação que o servidor de correio recusou. Essa tarefa não responde ao pedido de identificação: concluí-la não muda nenhuma data, e nada volta a enviar a resposta de identificação. O que fazer: responda você mesmo ao pedido de identificação do corretor, depois corra `tasks done` na tarefa `dead_address` e siga a recusa: feche o caso com `cases close REF --reason TEXT` só quando a recusa o indicar, e depois feche a tarefa; o H024 desaparece quando o caso estiver fechado. Se `tasks done` for aceite logo, ainda há outra coisa a acompanhar o caso. Então, deixe o caso aberto enquanto `cases show REF` indicar outra carta ainda à espera de sair (`planned`, `drafted`, `sending`, `send_unknown` ou `form_pending`) ou uma linha `deadline` que diga `open` com uma data ainda não passada (a data de identificação suspensa diz `open (paused)` e não conta); só feche o caso quando já não restar nenhuma e tiver corrido desde então uma execução real (`auto --send` ou a execução diária agendada). O H024 mantém-se até o fechar.
- **Menor.** Novo na v0.4.1: ao ligar-se ao seu fornecedor de correio, o programa cumprimenta-o com o endereço que o seu computador usa nessa ligação, por exemplo `[192.0.2.10]` ou `[IPv6:2001:db8::10]` (a v0.4.0 enviava o nome do computador ou o seu endereço local). Atrás de um router doméstico, em IPv4, é um endereço privado, como `[192.168.1.10]`, que diz pouco sobre si. Em IPv6, ou sem um router doméstico pelo meio, é o seu endereço público na internet. Alguns fornecedores podem escrever o cumprimento na linha `Received:` que acrescentam a cada carta, e assim um corretor pode ver esse endereço mesmo quando, de resto, o fornecedor esconde o seu endereço. Isto não foi verificado em nenhum fornecedor. O que fazer: nenhuma definição do programa desliga isto nem muda o cumprimento. Se isto lhe importar, pergunte ao seu fornecedor de correio se escreve o cumprimento na linha `Received:`, ou envie a partir de uma rede em que o seu computador chegue ao fornecedor por IPv4, através de um router doméstico.
- **Menor.** O conjunto de testes da v0.4.0 não terminou no macOS: os trabalhos de macOS pararam no limite de tempo, no passo dos testes unitários. Foi encontrada uma causa provável, alterada na v0.4.1: os processos de teste bloqueados estavam à espera enquanto a ligação ao servidor de correio pedia ao computador o seu próprio nome de rede, e essa ligação já não o pede. Não se sabe se o conjunto de testes termina agora no macOS. O macOS continua sem suporte. O que fazer: não use o programa no macOS.
- **Menor.** Um pormenor cosmético de janela de datas (registado em `reference/OPERATIONS.md`, secção 10): quando uma prorrogação reabre uma janela de lembrete, a linha antiga falhada é reaberta em vez de se criar uma nova. O que fazer: nada.
- **Menor.** Uma pasta de dados escrita por uma versão anterior não publicada, a meio de um caso numa cadeia de reendereçamento, não é migrada. Nenhuma versão publicada escreveu uma pasta assim. O que fazer: nada, para uma pasta criada por uma versão publicada.

**Não é um defeito, mas pode acontecer-lhe:** se o endereço de um corretor mudar depois de libertar um rascunho de apagamento, o programa cancela essa carta em vez de a enviar e volta a abrir a tarefa do rascunho. O que fazer: corra outra vez `cases release-erasure REF` (só uma pessoa). Se a resposta disser que o rascunho estava desatualizado, é porque foi escrito um rascunho novo: leia-o (`tasks show ID` indica o ficheiro) e corra `cases release-erasure REF` mais uma vez. A carta sai na execução seguinte.

**Nunca testado:** um servidor de correio ou uma caixa de correio reais, a página EDAA real, `adchoices --automated`, a configuração do agendador fora de pastas de teste, os modos de ficheiro POSIX, o macOS, as citações legais contra os textos oficiais, uma leitura nativa do README em português.

## ⚠️ Não é aconselhamento jurídico, e ainda não foi testado no terreno

**Nunca foi executado contra um corretor real. As citações legais não foram comparadas com os textos oficiais (20 de 39 estão marcadas UNVERIFIED). O texto em português, e o de todas as outras línguas, não foi lido por um falante nativo. O código foi escrito e revisto por modelos de IA, não por um jurista nem por um auditor de segurança.** Leia cada carta antes de aprovar a língua. Termos completos: **[DISCLAIMER.md](DISCLAIMER.md)**.

## Gratuito, e assim continua

Licença MIT. Sem versão paga, sem telemetria. Feito por **[mowei.pt](https://mowei.pt)**.

<p align="center">
  <a href="https://mowei.pt"><img src="docs/images/mowei-banner.svg" alt="mowei.pt — ferramentas gratuitas" width=80%></a>
</p>

<p align="center">
  <a href="https://mowei.pt"><b>&#127477;&#127481; mowei.pt &mdash; ferramentas gratuitas</b></a>
  &nbsp;&middot;&nbsp;
  <a href="https://buymeacoffee.com/letsmoweis"><img src="https://img.shields.io/badge/%E2%98%95-Buy%20me%20a%20coffee-FFDD00?style=for-the-badge" alt="Buy me a coffee"></a>
  &nbsp;&middot;&nbsp;
  <a href="https://ko-fi.com/letsmowei"><img src="https://img.shields.io/badge/Ko--fi-support-FF5E5B?style=for-the-badge&logo=ko-fi&logoColor=white" alt="Ko-fi"></a>
</p>

O apoio é totalmente opcional.

## Licença

[MIT](LICENSE). Fontes de terceiros e respetivas licenças: [NOTICE.md](NOTICE.md).
