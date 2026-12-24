# MyPools Terminal — Uniswap V3 & V4 na Base (TUI)

Versão 100% em terminal (TUI interativa com `rich`) do **MyPools** para acompanhar suas pools de liquidez **Uniswap V3 e V4 na rede Base**, exibindo em tempo real:

- **Valor Investido (USD)**
- **Valor Atual (USD)** (liquidez + taxas)
- **Ganho de Taxas (USD e por token)**
- **Perda Impermanente (Impermanent Loss — USD e %)**
- **Perda por Inflação do Dólar (USD e %)**
- **Resultado Real** (considerando taxas e inflação)
- **Detalhes por Pool** com barra visual do range de preço (ticks), preços dos tokens e link da Uniswap

## Como usar

1. Confira ou edite o arquivo `.env` com a **chave pública** da sua carteira em `WALLET_ADDRESS`:
   ```env
   WALLET_ADDRESS=0x...
   ```
2. Inicie o dashboard interativo no terminal:
   ```bash
   python3 run.py
   ```
   Ou rode em modo snapshot (imprime uma vez e sai):
   ```bash
   python3 run.py --once
   ```
   Ou em JSON (útil para scripts / `jq`):
   ```bash
   python3 run.py --json
   ```
   Você também pode definir um intervalo customizado de atualização (em segundos):
   ```bash
   python3 run.py --interval 60
   ```

## Atalhos no Dashboard (TUI)

| Tecla | Ação |
|---|---|
| `↑` / `↓` ou `k` / `j` | Navegar entre as pools ativas |
| `r` | Atualizar agora (consulta RPC em background) |
| `s` | Alternar ordenação (Valor Atual, Resultado Real, Taxas, IL) |
| `i` | Alternar intervalo de atualização (`1m`, `5m`, `15m`, `30m`) |
| `e` | Editar `.env` no editor do terminal e recarregar |
| `c` | Editar `data/positions_cost_basis.json` no editor do terminal e recarregar |
| `o` | Abrir a pool selecionada na Uniswap (navegador) |
| `q` | Sair |

## Observações sobre V4 e Custo Inicial

- **Uniswap V3**: descoberta 100% automática via RPC público da Base.
- **Uniswap V4**: informe `UNISWAP_V4_TOKEN_IDS=id1,id2` ou uma `ALCHEMY_API_KEY` gratuita no `.env`.
- **Investimento Inicial e Data**: salvo em `data/positions_cost_basis.json`. Pressione `c` dentro da TUI para editar `invested_usd`, `initial_amount0`, `initial_amount1` e `entry_date` (`YYYY-MM-DD`).
