# E1：中途失败后的零残留授权

开发基线：`ea179f0`。这份交付用于 代码审查与人工确认；不代表已部署或完成真钱验证。

## 规则与持久化

每个有效计划开始前，先将 `expected.approvals` 的 `(chain, wallet, token, spender)` 写入 `allowance_scope` 并 fsync，随后才检查额度、发送交易。每笔 approve 广播还记录 spender、原始整数额度与 `revoke_only`。进程退出不会丢失可能残留的对。

成功以及**状态已知的失败**都走逐对「读取 allowance → 必要时 approve(0) → 再读取」。R2 恢复原有自动重试语义：本计划零广播、所有声明对读回均为 0 时，只记 `residual_cleared` 并照常抛出原异常，不创建暂停，下一轮可以重试。没有声明对的 decrease 等计划无需清零，也适用零广播重试。

已有任何广播（含清零广播）则保持暂停；零广播但读到非零授权时，在发送 revoke **之前**暂停；读回失败同样暂停并保留 pending。某对清理失败或仍有残留时，继续尝试其他已声明对；一旦发生未知发送，立即停止所有后续交易。这样既保留失败清零，也不会把一次发送前的暂时拒绝变成人工恢复门，阻断后续调仓或撤出。

清零通道 `Sender.revoke_call` 同时验证：

- calldata 必须逐字节等于 `approve(spender, 0)`，native value 为 0；不接受 multicall、非零 approve、附加 calldata 或其他方法。
- token/spender 必须同时在调用方传入的集合与本钱包、本链的持久审计声明中；调用方扩大集合无法扩大权限。
- 保留 armed、chain ID、单次 preflight、estimateGas、gas 价格上限、每笔 gas USD 上限。零额度清理不要求给 ERC20 本身估值，但仍要求原生 gas 的 USD 价格。
- 只绕过暂停和单日净投入额度。gas 的最坏情况保留、实际 mined gas 与归属日期仍进入原有账本；不修改 E2-FIX 的区块哈希绑定、返回额度或重检规则。

gas USD 上限沿用 `Caps.per_tx_usd`；默认 BSC / Robinhood gas 价格上限为 5 / 1 gwei。清零不是无限 gas 例外。

结果写入 `residual_cleared`；需要暂停时，暂停文件保留原原因并附 `residuals=cleared`、`still_pending` 或 `state_unknown`。状态更新用临时文件 fsync 后原子替换，空的暂停标记也视为暂停。

R3 将回执落定证据与额度记账分开。正常发送、人工恢复和旧 approve 证据恢复共用 `bound_receipt`：from / to / transactionHash 必须存在、非 null、格式有效且与钱包 / 调用 / hash 匹配；status 只能是 0 或 1；blockNumber 是非负十六进制整数；gasUsed 与 effectiveGasPrice 都是正的十六进制 uint256，gasUsed 还不能超过已有 gas_limit。任何字段缺失、类型错误或非法数值都保持未知，验完之前不写本次正常发送的 mined，也不清未知状态、不发 revoke。

严格验证后独立 fsync `receipt_bound`（版本、bid、hash、链、钱包、目标及已验数值）。E2 的 `resolve_in_flight` 和 18 个额度 / 返回记账函数保持原样；它们写的普通 mined 只用于账本，不能作为未知恢复的授权。即使跨新 Sender / 新 Guard 先调用 spent_today，未知交易仍须有严格绑定证明；人工恢复会重新查验**所有没有严格证明的旧 mined**。已有普通 mined 不重写，只补独立证明，因此原账本日期、gas 与净投入计算不变。正常旧账本若没有 pending / unknown，不会仅因升级缺少新证明就启动暂停；这不豁免后续人工恢复的重新校验。

## 失败出口表

下表覆盖 `execute`、其单笔发送与 follower 的失败出口。授权会不会留下，须由实际 allowance 读回判断；不能由错误文本推断。

| 出口 | 改动前暂停 / 状态 / 残留风险 | E1 行为 |
|---|---|---|
| 计划链、钱包不符或 exact approvals 无效 | 发送前拒绝，不暂停；没有本次发送 | 不授予清零权限，不发送；已有未完成计划仍须人工恢复 |
| 全计划 / 后续 stage / 单笔额度拒绝 | 不一定暂停；旧 finally 可能被同一日额度挡住，前置 plan_caps 甚至不进 finally | 有效声明先持久化；零广播且授权全零则不暂停；否则暂停并清零，日额度不阻拦清零 |
| 估值缺失、单笔 preflight / estimateGas / gas 价格拒绝 | 发送前已知；前面可能已有成功 approve | 零广播且授权全零则自动重试；有广播、非零授权或读回失败才暂停，清零仍需通过预检与 gas 限制 |
| 链上 status=0 | 暂停，跳过旧清零；之前 approve 可残留 | 已收到落定回执，保持暂停并清零 |
| 广播抛错，含 subprocess / transport 原生异常 | 暂停或异常逃逸；可能已发送，nonce 未知 | 不发清零；写 `residual_pending` 与结构化告警 |
| 无回执、查询一直失败、畸形回执或 from / to / hash 不符 | 暂停或异常逃逸；交易结果不能确认 | 不发清零；写 pending，人工确认落定 |
| mined 后返回额度记账等本地异常 | 部分出口可能不暂停；原 finally 未区分状态 | 已知落定可清零，原异常仍返回；不解除暂停 |
| 成功计划后的 allowance 读回 / 清零失败 | 清零本身也受单日额度限制 | 保留 pending；已知失败尽力处理其他对，未知发送立即停 |
| follower 在动作前验证仓位、目标或读取余额失败 | 没开始动作，不产生本次授权 | 保留原有拒绝 / 读取失败行为 |
| follower 动作内异常 | 广播过才暂停，留下 inflight；旧 Sender 可能跳过清零 | Sender 已知失败先清零；有未落定广播时补 pending；原仓位部分记账保留 |
| follower / 进程中途死亡、重启发现 inflight | 暂停，不知道停在哪一步 | 从持久声明恢复 pending，不发交易；不复制 inflight 原文到告警 |
| 无 follower 的 Sender 在未完成 scope 后启动新计划 | 原来无授权恢复门 | 暂停并登记 pending，新计划不发送 |
| follower 成功交易后的仓位账本 / 报告异常 | 交易可能已完成，账本需人工核对 | 保留原有处理；授权由 Sender 完成清零，不能把清零等同于仓位恢复 |

`residual_pending` 审计和 `live_alerts.log` 只包含固定 reason、链、钱包及授权对等结构化字段，不含 RPC 原文、URL 或凭据。未知态的 follower 错误告警也只投影错误类别；普通已知失败的既有诊断保留。

## 人工恢复

由操作员先停止 armed follower，确认没有并发 Sender，再调查在途交易及实际仓位。不要删除 `SEND_PAUSED`、scope 或审计记录来恢复。

```sh
uv run python -m lpbot.exec.wallet_cli send-status --state DIR
uv run python -m lpbot.exec.wallet_cli send-revoke --state DIR --note '调查结论' \
  --chain bsc --armed --signer onchainos --onchainos-address WALLET
```

第二条命令首先要求所有未落定广播都有绑定的 mined receipt（status 0/1、blockNumber、transactionHash、from、to）。它也能使用 broadcast 预审计中的 hash 恢复「sent 还没写入就崩溃」的情况。缺回执时原地拒绝，不发送新 nonce。

如果旧广播没有 hash，人工须先从钱包发送记录确认**该次广播**的最终 hash，再增加 `--settled-tx BID=0xHASH`，可重复提供。映射是操作员对具体广播的确认，程序还会检查回执绑定，并拒绝复用其他广播的 hash；它不靠超时或 nonce 变化猜测已落定。找不到确切 hash 就继续暂停。

人工信任边界：程序能拒绝复用**本审计账本中**另一广播的 hash；但若操作员提供的是账本之外另一笔同 from / to 的交易，单靠回执无法证明它就是这次无 hash 的广播。此处仍依赖操作员核对钱包发送记录，将正确交易关联到 BID；不能把身份字段吻合误称为程序已经证明了 nonce 或 calldata 对应关系。

旧审计没有 wallet / spender 时，恢复命令从本钱包 approve 回执的 `Approval` 事件恢复对，校验 receipt.from、receipt.to、transactionHash 以及事件 token / owner；将恢复结果持久化后才允许清零。成功的旧 approve 缺事件、回执不可读或身份不符时，保持暂停，不猜 router / NPM。

`send-revoke` 逐对读回并清零，**成功后仍暂停**。`send-resume` 使用同样的连接及 signer 参数，先执行这一步再解除暂停；裸 `SendGuard.resume` 不能绕过 pending、未完成 scope 或在途广播。没有任何授权 / 发送痕迹的旧人工暂停仍可离线用原简便命令恢复。

`inflight.json` 始终保留。授权已归零不证明 NFT、余额及 live book 正确：操作员应核对交易、仓位和部分记账，按既有恢复流程处理 inflight 后，才重启 follower。留着 inflight 直接恢复，下一轮仍会暂停。多个链的钱包共用目录时，先分别清理；尚有其他链 / 钱包的 pending 时不能解除全局暂停。

## 历史盘点与读回审计

脚本 [audit_residual_allowance.py](../scripts/audit_residual_allowance.py) 用于离线盘点 `exec_audit.jsonl` 中的历史 `approve` 回执，并向链上只读核验每对 `(token, spender)` 当前 `allowance` 是否归零。

- 仅调用只读方法（`eth_getTransactionReceipt`、`eth_getBlockByNumber`、`eth_call`），支持请求次数与超时硬上限保护；
- 不会读取 Keychain、私钥或发送任何链上交易。

## 本地验证

相关单测覆盖正常清零、失败路径回收、非授权预检拒绝不误停、回执身份绑定以及跨进程恢复保护（`tests/test_residual_allowance.py`、`tests/test_residual_recovery_cli.py`、`tests/test_residual_retry_r2.py`、`tests/test_receipt_binding_r3.py`）。实盘启用前请先在隔离 Anvil 分叉演练完整开仓、失败撤回与恢复路径。

## 批准后的 ≤$10 真钱验证方案

这部分由 operator 在两审与业主批准后执行，本次开发不运行。先在隔离 anvil 分叉、临时钱包演练：小额 approve 成功后，让 mint 在 preflight 后、实际发送前出现可控 revert；确认只有已知 status=0 才自动清零。另演练广播后停进程 / 延迟 receipt，确认无额外发送、pending 持久化，回执落定后人工清零。禁止在真实链故意制造未知发送或故意浪费失败 gas。

真钱正常往返预算总额 ≤$10，沿用原 per-tx / daily / gas 闸门。选择会留下少量精确授权余额的正常 mint，退出后核对每个历史 token / spender allowance 为 0，审计 revoke-only 的 calldata 都是零 approve、gas 入账、没有额外资本扣账；随后同预算 reopen / exit 验证 E2 返回额度和每日净投入规则仍有效。保留 tx hash、区块、audit、前后余额 / allowance 和仓位账本证据。只为验收失败清零路径的故障注入留在 anvil；若正常真钱流程无故障，不声称已实测真钱失败路径。
