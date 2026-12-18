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

> **Pré-lançamento (v0.3.1). Ainda não serve para uma caixa de correio real. Nunca foi testado com uma caixa de correio real.** Os defeitos em aberto estão em [Problemas conhecidos nesta versão](#problemas-conhecidos-nesta-versão).

---

:fire: ***Novidades*** :fire:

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

**Pré-lançamento (v0.3.1). Ainda não serve para uma caixa de correio real. Nunca foi testado com uma caixa de correio real.** Os defeitos listados na v0.3.0 têm correção nesta versão ([changelog](CHANGELOG.md)). Continuam em aberto:

- Uma resposta «mudámos de morada» que chegue a cerca de dois dias do pedido de acesso (ou perto da data prorrogada) pode provocar dois lembretes para o mesmo pedido no mesmo dia.
- Uma resposta revista tarde que desmente o silêncio pode deixar um pacote de queixa `silence_erasure` pronto e uma tarefa de apresentação aberta, com um texto que se contradiz. Vale para uma resposta à carta de apagamento (o pacote pode dizer que não foi registada nenhuma resposta) e para uma resposta ligada à carta de acesso; uma recusa ligada à carta de acesso pode deixar um pacote de recusa pronto e um pacote de silêncio pronto. Confirme cada pacote com as suas próprias cartas antes de o apresentar.
- Uma resposta que chegue logo depois do fim de uma janela de lembrete pode deixar essa janela marcada como cancelada em vez de falhada, e o texto de recusa diz então que o prazo foi cancelado.
- `complaint mark-filed` ou `complaint show` usado com o nome de um pacote retirado aplica-se ao pacote reconstruído.
- Um pormenor cosmético de janela de datas (m6, registado em `reference/OPERATIONS.md`, secção 10): quando uma prorrogação reabre uma janela de lembrete, a linha antiga falhada é reaberta em vez de se criar uma nova.
- Uma pasta de dados escrita por uma versão anterior não publicada, a meio de um caso numa cadeia de reendereçamento, não é migrada. Nenhuma versão publicada escreveu uma pasta assim.
- Depois de um lembrete ter saído, um formulário de corretor que você volte a submeter pode deixar o caso parado: sem mais lembretes, sem pacote de queixa, as duas datas de resposta terminam falhadas e a janela é cancelada. Não volte a submeter o formulário de um corretor depois de um lembrete ter saído; se o fez, trate esse caso à mão.
- Um pacote `silence_erasure` pode dizer falsamente que um pedido foi cumprido (por exemplo «BR-…-02 met») depois de uma resposta «mudámos de morada» seguida de uma segunda resposta com dados e com referência. Confirme cada pacote com as suas próprias cartas antes de o apresentar.
- Se corrigir a classe de uma resposta para uma que não responde ao pedido (por exemplo, responder à tarefa de revisão `erasure_data` com «acknowledged», ou usar `classify set`), o caso pode ficar em silêncio: sem lembrete, sem pacote de queixa, sem tarefa. Depois de uma correção destas, acompanhe esse prazo você mesmo.
- Uma revisão tardia de uma resposta `no_data` ou `erasure_confirmed` que chegou antes de a carta de apagamento ter saído pode deixar um pacote `silence_erasure` pronto e uma tarefa de apresentação aberta no caso que essa revisão depois fecha. Confirme o pacote com as suas próprias cartas antes de o apresentar e rejeite a tarefa se o corretor já tinha respondido.
- Podem sair dois lembretes para a mesma data de resposta, por isso um corretor pode receber dois lembretes para a mesma data. Não se conhece nenhuma solução alternativa.
- Uma carta de silêncio pode ser enviada antes de a sua data mais o período de tolerância ter passado. Não se conhece nenhuma solução alternativa.
- Se corrigir a classe de uma resposta de prorrogação para «acknowledged», pode sair um lembrete cerca de 11 semanas tarde, a citar a data errada. Não se conhece nenhuma solução alternativa.
- Depois de uma resposta «mudámos de morada», pode sair uma carta a mais para a nova morada mesmo que o corretor já tivesse respondido à primeira carta, e pode seguir-se um lembrete. O prazo legal não se desloca. Não se conhece nenhuma solução alternativa.
- Depois de corrigir a classe de uma resposta, a tarefa de revisão que ela abriu pode ficar aberta, e uma recusa corrigida para «acknowledged» mantém o seu pacote de recusa. Nenhuma solução alternativa foi verificada: veja você mesmo as tarefas abertas e os pacotes desse caso antes de apresentar o que quer que seja.
- Um caso fechado nunca volta a abrir, por isso uma resposta cuja classe de fecho corrija depois (por exemplo para «acknowledged») deixa o caso fechado. A tarefa di-lo; nada o reabre. Não se conhece nenhuma solução alternativa.
- Se corrigir a classe de uma resposta para uma que tem efeito (uma prorrogação ou um pedido de mais informação), a correção não aplica nada: a tarefa di-lo e você tem de agir à mão. Não se conhece nenhuma solução alternativa.
- Quando corrige uma resposta de prorrogação para outra classe, um lembrete que já tinha sido enviado continua datado a partir da data prorrogada. Nenhuma solução alternativa foi verificada: confirme você mesmo as datas desse caso.
- O conjunto de testes não termina no macOS (os três trabalhos de macOS bloquearam no passo dos testes unitários, execução de CI 49437382802). O macOS não é suportado por agora. Ubuntu e Windows passam em Python 3.11, 3.12 e 3.13.

**Nunca executado por ninguém:** um servidor SMTP ou caixa de correio reais, a página EDAA real, `adchoices --automated`, `scheduler-setup` fora de pastas temporárias, os modos de ficheiro POSIX localmente, as citações legais contra os textos oficiais, uma leitura nativa de `README.pt.md`.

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
