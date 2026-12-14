# Lar Finance MCP Server (`lar-finance-mcp`)

Servidor MCP local em Python 3 puro (zero dependências externas, protocolo JSON-RPC 2.0 sobre `stdio`) para consultar e atualizar de forma não destrutiva o Plano Mensal do Lar Finance diretamente pelo Antigravity.

## 1. Gerar o token `LAR_FINANCE_API_TOKEN` com segurança

Execute no terminal para gerar um token aleatório criptograficamente seguro:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Configure a variável de ambiente no servidor do Lar Finance (EasyPanel ou `.env` local):

```bash
LAR_FINANCE_API_TOKEN="<COLE_O_TOKEN_GERADO_AQUI>"
# Opcional: fixe o ID numérico ou UUID do Lar caso exista mais de um ativo
# LAR_FINANCE_HOUSEHOLD_ID="1"
```

> **Segurança:** se `LAR_FINANCE_API_TOKEN` não estiver definido no servidor Django, a autenticação por token de ambiente permanece desativada e nunca abre acesso.

## 2. Configurar no Antigravity (`~/.gemini/config/mcp_config.json`)

Adicione o bloco `lar-finance` em `~/.gemini/config/mcp_config.json` (ajuste o caminho absoluto para o seu repositório e a URL do seu Lar Finance):

```json
{
  "mcpServers": {
    "lar-finance": {
      "command": "python3",
      "args": [
        "/Users/ludsoncorrea/Dev/lct/finanpy/mcp/lar-finance-mcp/server.py"
      ],
      "env": {
        "LAR_FINANCE_URL": "https://seu-lar-finance.exemplo.com",
        "LAR_FINANCE_API_TOKEN": "<COLE_O_TOKEN_GERADO_AQUI>"
      }
    }
  }
}
```

Proteja as permissões do arquivo de configuração para que apenas o seu usuário possa lê-lo:

```bash
chmod 600 ~/.gemini/config/mcp_config.json
```

## 3. Ferramentas disponíveis (sem exclusões destrutivas)

- `lar_month_summary`: resumo mensal (entradas, saídas, pago, restante, saldo, cartões, breakdown e linhas).
- `lar_list_items`: lista itens ativos filtrados por texto, tipo, titular, direção e mês.
- `lar_get_item`: detalhes de um item e histórico de registros mensais.
- `lar_projection`: projeção multi-mês (totais e matriz de entradas/saídas).
- `lar_cards_and_debts`: cartões agrupados por titular, faturas futuras e progresso de parcelas/empréstimos.
- `lar_create_item`: cria item com deduplicação automática por nome normalizado + direção.
- `lar_mark_paid`: marca ou desmarca pagamento de um item em um mês (reversível).
- `lar_update_amount`: atualiza o valor exato (`Decimal`) de um item em um mês.

Nenhuma operação `DELETE` é exposta via MCP.

## 4. Testar localmente

```bash
python3 -m unittest mcp/lar-finance-mcp/test_mcp_server.py
```
