# ETF三类任务当前冻结指针（live Prompt authority）

本目录只保留一个当前指针：`ETF_THREE_TASKS_CURRENT_FREEZE.json`。三类任务在 ChatGPT 定时任务界面保存的 live Prompt 与 Schedule 是唯一运行配置；current main 中的文件仅用于审计、测试、生产协议映射和回退登记，不得覆盖 live 配置。

读取顺序：

1. 先读取 `ETF_SYSTEM_INDEX.md`；
2. 再读取本清单；
3. 按 `task_id` 选择唯一任务记录；
4. 按入口身份和运行身份选择本次对象；
5. 按 `content_hash` 绑定 FINAL_CONTENT、completion、event、REPORT、notification 和 provider result；
6. 若任一层缺失，按清单中的失败分类记录后置交接未闭环；不得使用历史对象补绑，也不得阻断已冻结并输出的合法正文。

仓库快照保存逐项回读得到的 Prompt 与 Schedule 原文，并用每个文件的 Git blob SHA 标识仓库副本。平台原生 hash 未公开时必须明确记录 `NOT_EXPOSED_BY_UI`；Git blob SHA 不是平台 hash，也不得伪装成平台提供的 hash。

回读及快照记录与最终冻结状态分开：三项任务已完整回读不代表已经通过合并后真实运行验收。只有 current pointer 的 `freeze_status` 为 `SEALED`，且注册表记录的验收条件全部满足时，才能宣称三类任务完成最终冻结。

历史封存文件只能审计和回退，不能作为运行时规则。仓库冻结记录不构成第二规则源，不新增任务、workflow、producer、checker、state或writer。
