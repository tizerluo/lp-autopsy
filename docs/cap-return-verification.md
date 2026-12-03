# E2：返还核验与单日额度

单日额度继续按 `gross_spent_today - returned_today` 计算，交易的支出和返还仍归同一个 UTC booking day。本次修复返还核验、同块分配和核验重试；上线仍需 代码审查与人工确认及不超过 $10 的真实往返验证。

## 方案 C 与信任边界

每个有价格的转入 token 都必须满足：

1. 回执 `blockHash` 与主节点按 `blockNumber` 读取的区块头 `hash`、`number` 一致。
2. 历史 `balanceOf` 使用 [EIP-1898](https://eips.ethereum.org/EIPS/eip-1898) 的 `{"blockHash": ..., "requireCanonical": true}`；前一状态使用该区块头的 `parentHash`。主节点历史读取失败时，archive 也必须接收同样的对象，不退回块号。
3. 主节点另读 `latest` 的同 token 余额。不支持 hash 对象、身份不一致、历史不可读或 latest 不可读，均不给该 token 新增返还，列为 unverified。

按原始 token 单位分配：

```text
block_budget = min(max(0, balance(receiptHash) - balance(parentHash)), balance(latest))
credited_raw = min(receipt_logged_in, max(0, block_budget - allocated_to_other_own_receipts))
```

出账日志不加回余额增量；日志转入上限仍保留，外部充值不能单独产生返还。只有核验后的数量按原来的价格函数换算成 USD。

**仍信任单个 RPC 的数值。** blockHash 防止混用块号对应的其他区块或分叉，不是余额真实性证明，也没有增加第二来源一致性要求。latest 只限制**这次核验的区块预算**；同块其他已记入数量会扣除，其他区块的返还不会从它扣除。因此，同一 token 当天有多个不同块的回执时，累计 returned 原始数量可以超过当前 latest 余额；这不是“当日累计信用≤latest”的保证。例如两块各记 40 个 token、各次 latest 都为 40，当天可累计 80。

每次核验仍信任主节点报告的 latest 数值；主节点本身谎报数值时没有独立验证。这个上限是核验时点快照，已核验的历史记录不会因随后正常支出而自动撤销。若过几小时才重新核验，资金已经重新投进 LP、花出或换成其他 token，原 token 的 latest 会变小，记入的返还也会更少，甚至为零，属于更严格的记账。此版采用一审允许的文档方案，不增加跨区块的当日累计 latest 上限。

## 同块增量只分配一次

`reconcile_returns` 对本轮可读回执按 `(blockNumber, transactionIndex, tx_hash)` 排序，先序交易先取可用增量。同一 `(wallet, chain, token, blockHash)` 的已记账原始数量从预算中扣除，剩余部分才给下一笔。新增 `returned` 记录保存 wallet、chain、blockHash、parentHash 和每个 token 的 allocation；audit flush + fsync 后才算分配落盘。

重启从每个 tx 最新的 `returned` 记录重建分配。重试本 tx 时排除自身旧分配，因为新记录替换它；不会排除其他 tx 的信用。早序回执若晚于其他已记账交易才可读，只能取得剩余预算，避免事后重复授信；这可能比分配所有回执时更严格。

旧账没有 allocation 元数据时，根据其 `mined.block` 和已核验的转入日志原始数量保守预留同块预算；`short.verified` 用于限制该数量，unverified token 不预留。旧记录缺少 wallet/hash 证据时，不用它来证明还有额外预算，也不追溯重写历史返还。真实账本对比的范围见 `reports/e2fix-ledger-replay.md`。

## 重试持久化与错误隔离

初次补记加最多 3 次重试，相邻核验至少间隔 600 秒。每次读取回执之前，先写 `return_recheck_attempt` 的 attempt 和时间并 fsync；读不到回执、读取异常或进程在其后退出，都消耗一次预算。已有旧版 `recheck` 记录也计入预算，重启不归零。

回执失败写 `return_recheck_failed`，不新增信用，保留此前安全账值；余额或价格核验异常写失败审计并将本次返还记零。错误审计只记录错误类名，不复制 RPC 原文。`spent_today` 和 `execute` 的 reconcile RPC 失败不会越过这层；本地审计/存储失败仍停止执行，以保留先落盘后读取的约束。

正常与 kill 撤出都进入 `Sender.execute`，其在 `precheck_caps` 之前直接调用 `reconcile_returns`；随后 `precheck_caps`、`precheck_stage` 和 `SendGuard.check` 使用 guard 的账值。因此撤出也受本次异常隔离保护。真实额度限制和其他发送保护照常检查。

## 离线验证

环境、缓存和临时文件都留在本工作树 `.e2fix/`，不写 `.venv`：

```sh
mkdir -p .e2fix/tmp
export TMPDIR="$PWD/.e2fix/tmp"
export UV_CACHE_DIR="$PWD/.e2fix/uv-cache"
export UV_PROJECT_ENVIRONMENT="$PWD/.e2fix/python-env"
export PYTHONDONTWRITEBYTECODE=1
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
export LPBOT_FORK_TESTS=0
export LPBOT_SECRET_HYPERRPC="offline-$(uuidgen)"
export LPBOT_SECRET_HYPERSYNC="offline-$(uuidgen)"
uv sync --frozen
uv run --frozen --no-sync pytest -q -rs --deselect tests/test_exec_send.py::test_keychain_wallet_roundtrip --basetemp=.e2fix/pytest-full
```

R2 删除签名拦截脚本，直接用正常 pytest 跑本地测试密钥的签名与假链广播测试，全部是测试数据，不使用真钱包或发送真实交易。复跑时用 `--deselect tests/test_exec_send.py::test_keychain_wallet_roundtrip` 排除实际读写 macOS Keychain 的独立用例，不改变仓库测试的默认行为；默认 online/fork 用例仍跳过。秘密扫描通过临时合成的 `LPBOT_SECRET_HYPERRPC` / `LPBOT_SECRET_HYPERSYNC` 环境值执行，不读取实际 Keychain。所有临时私钥文件和缓存都在本工作树内。

真实 audit 的只读副本逐日复算由 `scripts/replay_e2_cap_ledger.py` 完成。它对比实际旧/新 SendGuard 的既有记账结果；审计缺失历史/latest 余额和 receipt hash 等证据，不代表对历史返还重新做了链上方案 C 核验。发布前的真实往返由后续授权阶段执行。

本次结果（细节和源码 SHA256 见 `reports/e2fix-validation.json`）：

- 区块头不可读用例改为先 unverified 记零；区块头恢复也不能跳过 600 秒重试间隔，满 601 秒后核验成功才记入 44.91 USD，booking day 不变。定向和全套结果见 R2 验证记录。
- 将 `ba43852` 的 `src/`、`config/` 解包到 `.e2fix/baseline/`，用 `PYTHONPATH="$PWD/.e2fix/baseline/src:$PWD/tests"` 运行同一个新测试文件：12 failed、0 skipped、0 收集错误，每个新用例均反证基线。
- R2b 常规 pytest：815 passed、15 skipped、1 deselected、0 failures，完整收集 831 项；R1 曾被拦截的 18 项本地测试签名全部通过。15 项跳过是 fork 6、online 9；仅实际 Keychain 用例通过上述命令排除，没有签名类跳过。具体结果见 `reports/e2fix-validation.json`。
- 原始假 archive 反例：gross 190、日志/假 archive 100、latest 实有 40，记返还 40；再申请 100 时按 250 超过 200 拒绝。同块两笔的信用合计最多等于一次块增量，重启不重复。
- 真实 729 条 audit 的 10-17 至 10-27 每日 gross / returned / net，完整副本与逐日末前缀两种口径对比旧/新代码，差异均为零；副本没有同链同块多笔自己的样本，该反例由合成回执覆盖。
