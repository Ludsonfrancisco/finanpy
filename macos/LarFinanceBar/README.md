# Lar Finance Bar (macOS Menu Bar)

Mini-app nativo do macOS (SwiftUI + AppKit, sem dependências externas) que fica
discreto na barra superior do Mac (ao lado do relógio) e fala diretamente com
a API `/api/planner/` usando o token guardado no **Chaveiro do Mac (Keychain)**.

## Recursos

- **Troca rápida de mês** (`‹` / `›` + atalho `Hoje`) e filtro por titular (`Todos | Eu | Esposa | Casa`).
- **Resumo minimalista Warm Obsidian & Brushed Bronze** com `Decimal` exato: Sobra prevista, Falta pagar, Cartões (atual e futuro) e Próximos em aberto (com baixa rápida).
- **Assistente rápido** inline (`/api/planner/ask/`).
- **Links diretos** para abrir o portal (preferindo o app instalado pelo Chrome em `~/Applications/Chrome Apps.localized/Lar Finance.app`), Faturas e Categorias já no mês selecionado.
- **Personalização nas Preferências** (`⚙`): escolher o que aparece na barra superior (`Só ícone`, `Sobra`, `Falta pagar`, `Cartões`), ocultar/exibir blocos, modo privacidade (`R$ ••••`) e iniciar com o Mac (`LaunchAgent`).

## Compilar e instalar

```bash
bash macos/LarFinanceBar/build.sh
open -a "$HOME/Applications/Lar Finance Bar.app"
```
