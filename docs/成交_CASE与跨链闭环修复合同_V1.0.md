# 成交 CASE 与跨链闭环修复合同 V1.0

本合同只约束仓库侧生产链，不修改 ChatGPT 定时任务界面的任务指令。

## 目标

成交事实确认后，系统必须在同一 canonical 写入事务中完成：

1. 成交事件唯一化与幂等；
2. CASE 资格判定及状态写入；
3. Trial/Confirm 生命周期起点或既有 CASE 更新；
4. 固定比例持仓风控基线重置或保持；
5. 账户派生事实与其部分确认边界标记；
6. 需要时触发正确 market phase 的市场快照；
7. 为后续完整账户回读保留勾稽引用。

## CASE 状态

- `CASE_OPEN`：成交与正式决策可确定绑定，已生成唯一 case_id。
- `CASE_CONTINUATION`：成交属于既有 CASE，不新建 CASE。
- `CASE_ATTRIBUTION_PENDING`：成交已确认，但无足够正式决策或既有 CASE 证据，暂不虚构 case_id。
- `CASE_RECONCILIATION_PENDING`：CASE 已建立，但完整账户或费用仍待回读。
- `CASE_CLOSED`：正式复盘完成并形成终局结论。

无正式决策的成交不得自动伪造 CASE；但必须持久化明确的待归因状态，不得只写“待复盘CASE”。

## 生命周期与风控

有明确 Trial/Confirm 关联时，同一事务必须记录 lifecycle_start、T+3 deadline、decision reference、weighted cost、protection status 和 peak-return baseline。未知费用、冻结资金、结算或可卖数量不得猜测，必须保留 pending 状态。

## 完整账户回读

完整账户事实到达后，按 event_id/idempotency_key、证券代码、方向、数量、金额和交易时间勾稽。任何不一致生成 reconciliation exception，不得静默覆盖成交事件或账户事实。

## 验收

必须覆盖：盘中/收盘上传、只有成交截图、重复上传、分笔成交、无正式决策成交、既有 CASE 续接、完整账户后到、费用未知/已确认、T+3 和固定比例基线重置。