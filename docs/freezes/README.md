# ETF三类任务当前冻结指针（live Prompt authority）

> **权威提示：执行或解释三类定时任务时，真正需要参考的是 ChatGPT 定时任务界面中该任务当前保存的完整指令（live Prompt）。** 仓库冻结文件只是某次回读的审计快照，用于追溯当时读到的内容、发现漂移和支持受控恢复；它不会随线上任务自动更新，也不能替代或覆盖当前 live Prompt。

本目录只保留一个当前指针：`ETF_THREE_TASKS_CURRENT_FREEZE.json`。三类任务在 ChatGPT 定时任务界面保存的 live Prompt 与 Schedule 是唯一运行配置。运行时若指令要求读取 current main 的规则、事实和协议，仍应按该 Prompt 的要求读取；仓库冻结副本本身不构成新的规则或运行指令。

若发现仓库快照与任务界面当前 Prompt 不一致，应以当前 live Prompt 执行本次任务，完整回读后记录差异并更新审计快照。不得把旧仓库副本直接粘贴回线上任务；修改 live Prompt 需要单独、明确授权。

冻结记录的用途是：

- 证明在某个时间点回读了哪一份完整 Prompt 与 Schedule；
- 通过仓库快照路径和 Git blob SHA 追溯存档内容，并识别仓库记录是否落后；
- 为经过授权的任务配置变更保留旧版本及回退证据。

读取顺序：

1. 先读取 `ETF_SYSTEM_INDEX.md`；
2. 对任务指令本身，回到 ChatGPT 定时任务界面读取该任务当前 live Prompt；
3. 再读取本清单和注册表，核对回读时间、任务身份、调度与仓库快照；
4. 按入口身份和运行身份选择本次运行对象；
5. 按 `content_hash` 绑定 FINAL_CONTENT、completion、event、REPORT、notification 和 provider result；
6. 若任一层缺失，按清单中的失败分类记录后置交接未闭环；不得使用历史对象补绑，也不得阻断已冻结并输出的合法正文。

仓库快照保存逐项回读得到的 Prompt 与 Schedule 原文，并用每个文件的 Git blob SHA 标识仓库副本。平台原生 hash 未公开时必须明确记录 `NOT_EXPOSED_BY_UI`；Git blob SHA 不是平台 hash，也不得伪装成平台提供的 hash。

回读及快照记录与最终冻结状态分开：三项任务已完整回读不代表已经通过合并后真实运行验收。只有 current pointer 的 `freeze_status` 为 `SEALED`，且注册表记录的验收条件全部满足时，才能宣称三类任务完成最终冻结。

历史封存文件只能审计和回退，不能作为运行时规则。仓库冻结记录不构成第二规则源，不新增任务、workflow、producer、checker、state或writer。
