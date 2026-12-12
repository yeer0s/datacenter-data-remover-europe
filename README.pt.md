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

> **Pré-lançamento v0.3.0. Ainda não serve para uma caixa de correio real.** As revisões encontraram catorze defeitos nesta versão, incluindo um lembrete que pode sair errado e um pacote de queixa que pode abrir cedo. Estão listados em [Problemas conhecidos nesta versão](#problemas-conhecidos-nesta-versão).

---

:fire: ***Novidades*** :fire:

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

**Pré-lançamento (v0.3.0). Ainda não serve para uma caixa de correio real.** As revisões encontraram os defeitos abaixo, incluindo um lembrete que pode sair errado e um pacote de queixa que pode abrir cedo. As correções estão a ser feitas e chegam numa versão posterior.

- **O CI está vermelho em Linux e Windows nesta versão** (os trabalhos de macOS não deram resultado: foram cancelados ou não tinham terminado). Um teste (`test_fix73_a_late_access_reply_does_not_answer_the_erasure_request`) falha em máquinas com o relógio em UTC, como os executores de CI. A falha está no teste: usa uma cópia antiga do pedido cuja hora de envio depende do fuso horário da máquina, por isso em UTC a resposta e a carta ficam com a mesma hora. A regra do motor (uma resposta tem de chegar estritamente depois de a carta ter saído) é a pretendida. Um teste corrigido chega na próxima versão. Este diagnóstico foi feito em Windows e ainda não foi confirmado por uma execução verde numa máquina UTC.
- Quando uma carta de oposição foi enviada entre o pedido de acesso e o respetivo lembrete, e o corretor envia depois dados sem referência, o texto da queixa pode ainda dizer que não foi registada nenhuma resposta substantiva.
- Num computador com o relógio a oeste de UTC (por exemplo, os Açores), o texto de uma queixa pode mostrar a data de um prazo um dia mais cedo.
- Se a uma prorrogação aceite se seguir uma pausa para mais informação, a janela de seguimento pode ser cancelada e nada acompanha o caso depois da nova data.
- Depois de um aviso de prorrogação feito a tempo, uma resposta posterior de «morada alterada» pode fazer a ferramenta enviar um lembrete que diz erradamente que o prazo legal terminou, e abrir um pacote de queixa antes da data prorrogada. Corrigido na próxima versão.
- A comporta de envio cancela uma carta de apagamento que a pessoa libertou à mão, se chegarem dados tardios para o pedido de acesso.
- A comporta de envio cancela para sempre uma carta de apagamento que uma falha temporária da caixa de correio atrasou.
- Num caso fechado, `complaint mark-filed` é recusado, por isso uma queixa realmente apresentada não pode ser registada.
- `cases close` é recusado num caso com queixa apresentada, por isso um aviso de saúde (H024) nunca desaparece.
- Uma resposta sem referência, que chegue antes da carta de apagamento, pode marcar o prazo de apagamento como cumprido.
- Dados enviados em resposta ao lembrete não planeiam nenhum apagamento; o caso fica parado.
- Uma mudança de fase só com nota pode criar um segundo pacote de queixa «outro».
- Depois de enviado um lembrete, uma prorrogação revista tarde deixa o caso sem seguimento.
- Um apagamento planeado por silêncio é cancelado para sempre quando chegam dados tardios.
- O teste automático de modelo é fraco: raramente chega aos estados de queixa apresentada, prorrogação e cancelamento pela comporta.

**Nunca executado por ninguém:** um servidor SMTP ou caixa de correio reais, a página EDAA real, `adchoices --automated`, `scheduler-setup` fora de casas de teste, testes de modos de ficheiro POSIX, citações legais contra as fontes oficiais, uma leitura nativa de `README.pt.md`.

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
