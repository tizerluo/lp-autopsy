# Adding a New EVM Chain or v3/v4 DEX

`lpbot` is designed so chain and DEX contract metadata live in configuration (`config/chains.yaml`) with minimal code changes.

## 1. Configure `chains.yaml`

Add a new top-level chain block in your working `config/chains.yaml` (copied via `lpbot init-config`):

```yaml
arbitrum:
  dex: uni_v3                                   # "uni_v3" (Uniswap v3 ABI) or "pcs_v3" (PancakeSwap v3 ABI)
  factory: "0x1f98431c8ad98523631ae4a59f267346ea31f984"
  npm: "0xc36442b4a4522e871399cd717abdd847ab11fe88"
  quoter_v2: "0x61ffe014ba17989e743c5f6cb21bf9697530b21e"
  router: "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45"
  wrapped_native: "0x82af49447d8a07e3bd95bd0d56f35241523fbab1"
  stables:
    - "0xaf88d065e77c8cc2239327c5edb3a432268e5831" # USDC
  usd_ref_pool: "0xc6962004f452be9203591991d15f6b388e09e8d0" # WETH/USDC 0.05%
  poll_seconds: 2
```

> **Tip (`pcs_v3` vs `uni_v3`)**: PancakeSwap v3 deploys pools through a separate `pool_deployer` address and returns a slightly different `slot0` tuple (`feeProtocol` as `uint32`). Set `dex: pcs_v3` and include `pool_deployer` for PancakeSwap v3 forks; use `dex: uni_v3` for standard Uniswap v3 deployments.

## 2. Register RPC Endpoints & Chain ID

1. **RPC endpoints (`src/lpbot/chain/rpc.py`)**: Add an entry to `CHAINS` with your chain's public RPC URL(s), optional archive RPC, and maximum `eth_getLogs` block span.
2. **EIP-155 Chain ID (`src/lpbot/exec/txsign.py`)**: Add `"<chain>": <chain_id>` to `CHAIN_IDS` if you plan to run local fork rehearsals or live execution.
3. **Optional v4 / Infinity contracts (`src/lpbot/v4/live_scan.py`)**: If the chain hosts Uniswap v4 (`PoolManager` / `StateView`) or PancakeSwap Infinity CL (`CLPoolManager`), add its singleton addresses to the v4 registry to enable `lpbot scan-v4`.

## 3. Verify Contracts On-Chain Before Paper or Live Use

Always confirm that:
- `factory()` on `npm` and `quoter_v2` matches your configured `factory` address.
- `WETH9()` on `npm` matches `wrapped_native`.
- `usd_ref_pool` pairs `wrapped_native` with one of your configured `stables`.
- Paper initialization succeeds cleanly:
  ```bash
  lpbot init --state-dir ./state/paper --cfg-dir ./config
  lpbot once --state-dir ./state/paper --cfg-dir ./config
  ```
- Before ever arming live execution, run an Anvil fork rehearsal (`lpbot live forkcheck --rpc-url http://127.0.0.1:8545 ...`) to confirm `decreaseLiquidity`, `collect`, `burn`, `swap`, `mint`, and residual allowance zeroing all pass on the target DEX router.
