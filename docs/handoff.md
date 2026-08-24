# Handoff — retomar o trabalho de outra máquina

> Instantâneo de **2026-08-24**, com `main` em `6d283ee`. Este documento
> envelhece: confira `git log` e `docs/ROADMAP.md` antes de confiar nele.

## Objetivo do produto

Substituir a planilha do proprietário. Três respostas, nessa ordem de
prioridade: **quanto gastei**, **onde gastei**, **estou melhorando**. Uso
doméstico, duas pessoas. Nada de complexidade que não sirva a essas perguntas.

## Ambiente local em cinco comandos

```bash
git clone https://github.com/Ludsonfrancisco/finanpy.git && cd finanpy
python -m venv .venv && . .venv/Scripts/activate && pip install -r requirements.txt
cp .env.example .env
python manage.py migrate && python manage.py seed_default_categories
python manage.py runserver
```

O `.env` não está no Git. Gere uma `SECRET_KEY` só desta máquina e use
`DEBUG=True` em desenvolvimento — sem isso o Django força HTTPS e tudo vira
301:

```bash
python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
```

Nunca copie a `SECRET_KEY` de produção nem as sete variáveis do R2. Elas vivem
apenas no EasyPanel.

## Onde o ciclo de categorização parou

O painel já calculava gasto por categoria, teto, taxa de poupança e fluxo de
seis meses. Faltava significado: toda importação OFX jogava os lançamentos em
`Não categorizado`, e o gráfico respondia com uma barra cinza só.

| Task | Entrega | Commit |
|---|---|---|
| 1 | `normalize_description` e `CategoryRule`; a confirmação da importação propõe categoria por linha | `5ab93f1` |
| 2 | 14 categorias iniciais por comando explícito | `f8aaf5f` |
| 5 | Categoria com `is_transfer` sai dos totais de gasto e continua no saldo | `f8aaf5f` |
| 3 | Tela `/transacoes/classificar/`: uma linha por estabelecimento | `6d283ee` |
| 4 | **Pendente** — mostrar a categoria sugerida em cada linha da prévia, antes de confirmar | — |

Decisões de desenho que valem mais que o código:

- o casamento de regra é por **trecho contido**, não igualdade, porque o banco
  trunca o mesmo estabelecimento de formas diferentes (`RESTAURANTE PERFIL` e
  `RESTAURANTE PERFIL CE`). O agrupamento da tela segue a mesma semântica;
- classificar **ensina a regra no mesmo gesto**. Ninguém mantém lista de regras;
- o que nenhuma regra reconhece fica **pendente de propósito**. Nada é
  classificado no escuro;
- uma transação já colocada à mão **nunca** é reescrita;
- semeadura de categorias é ato explícito, fora do bootstrap: casar por nome só
  é seguro quando nada re-executa por trás do usuário, e o bootstrap com lock é
  atravessado por toda requisição autenticada. O custo é assumido — um Lar novo
  nasce sem categorias até o comando rodar.

## Transferência entre contas

Marcar uma categoria como transferência tira os lançamentos dos **totais de
gasto**, e os mantém no **saldo da conta** — o dinheiro saiu mesmo dali. A
regra vive em [`transactions/queries.py`](../transactions/queries.py) e é lida
pelo painel e pelo `summary` da API, para web e app não discordarem.

Por que isso existe: o extrato real de agosto tinha cinco Pix entre as contas
do casal, somando R$ 5.321,05. Sem a exclusão, o mês marcava R$ 8.224,59 de
despesa contra R$ 6.015,00 de renda — 137% — em vez dos R$ 2.903,54 reais, com
51,7% de sobra.

## Estado da produção

- roda **v1.5.3** (`f8aaf5f`). A tela de classificação **não está no ar**;
- ledger **vazio**: `tx=0`, `source_refs=0`;
- os OFX já importados estão travados: `create_preview` recusa arquivo cujo
  SHA-256 pertence a um `ImportBatch` `completed` (lotes 4 e 5). O caminho é
  **baixar o extrato de novo** — o `DTSERVER` muda e o hash também —, nunca
  editar o banco;
- duas categorias duplicadas a remover pela interface: `Salário` (duplica
  `Salario`, sem acento) e `Fatura de cartão` (duplica `Cartão de Crédito`).

## Deploy não é push em `main`

Produção roda uma **imagem por digest imutável** do GHCR, e a CI só publica
imagem em **tag `v*`**. Push em `main` não gera imagem nenhuma.

1. CI verde em `main`;
2. criar e publicar a tag `vX.Y.Z`;
3. pegar o digest no log do job `Publish immutable GHCR image`;
4. trocar o campo **Imagem** em *Fonte*, no EasyPanel, e salvar;
5. **Implantar**;
6. `migrate`, `audit_household_integrity`, smoke público.

Backup verificado com SHA-256 **antes** de implantar, sempre. Guarde o digest
anterior: é o rollback.

## Design

Direção **A** aprovada. Pranchas em [`.design/lar-finance/`](../.design/lar-finance)
(`Main`, `Mobile`, `Classificar`), re-semeáveis pelo helper da skill `design`;
o canvas gerado fica fora do Git por tamanho.

Hierarquia: **quanto saiu → onde foi → está melhorando**, com o resto embaixo.
Tokens de `design/tokens.json`. Sem gradiente, sem roxo, sem card dentro de
card. "Está melhorando?" aparece em estado vazio enquanto houver um mês só —
inventar histórico seria bonito e falso.

## Open Finance / Pluggy — decidido, não esquecido

O plano **Dados** custa a partir de R$ 2.500/mês. O caminho grátis é
**Meu Pluggy + Conector 200**, gratuito por tempo indeterminado, uso pessoal.

Ficou para depois porque **não resolve o problema real**: o Conector 200 não
inclui categorização, que é recurso do plano pago. Ele automatiza a coleta, não
o entendimento — trocaria o encanamento sem abrir a torneira. Reavaliar só
depois de um ciclo completo funcionando com dado real.

## Como trabalhar aqui

- teste falhando primeiro, quando aplicável;
- antes de commitar: `ruff check . --config pyproject.toml`,
  `python manage.py check`, `python manage.py makemigrations --check` e a suíte
  completa (651 testes em 2026-08-24);
- não avançar de task sem autorização do proprietário;
- dinheiro em `Decimal` no backend, minor units no Flutter;
- `Household` é a fronteira obrigatória de leitura e escrita.

O restante das regras está em [`CLAUDE.md`](../CLAUDE.md) e
[`docs/ROADMAP.md`](ROADMAP.md).

## Próximo passo real

Baixar o extrato novo do Nubank e importar. Sem isso, tudo acima é código sem
dado — e a tela de classificação abre dizendo "Nada esperando decisão".
