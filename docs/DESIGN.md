# 数控硬质合金刀片 ISO 槽型俗称查询改写与涂层词典换版设计文档

## 1. 项目定位与核心目标
- **应用领域**：AI/ML - 搜索与推荐（工业紧固件与切削刀具在线查询改写及策略发布引擎）
- **工程定位**：将数控车间俗称检索词清洗解析、ISO 1832 槽型物理参数归一、同义词图消环扩展、脆性涂层断续切削风险拦截、数值稳定置信校准与 SQLite WAL 词典灰度换版整合为纯标准库可独立验证的后端管线。
- **目标场景**：机加工编程员与刀具选型工程师在检索刀片槽型和涂层牌号时，消除全半角及不可见字符导致的区间错位，拦截陶瓷/金属陶瓷在断续切削下的错代推荐，并在词典换版或回滚后自动失效下游陈旧缓存。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `insert_query_lexer` | 全半角/NFKC/零宽清洗与字符及 UTF-8 字节偏移精确回溯 | `CLI rewrite` / `POST /api/query/rewrite` | `src/carbide_insert_query/insert_query_lexer/` | `tests/test_insert_query_lexer.py` |
| `chipbreaker_norm` | ISO 1832 刀片型号与俗称主偏角、后角、圆弧、槽型归一 | `POST /api/geometry/normalize` | `src/carbide_insert_query/chipbreaker_norm/` | `tests/test_chipbreaker_norm.py` |
| `grade_alias_dag` | 有向别名图 Tarjan SCC 折叠消环与长度归一化束搜索改写树 | `POST /api/query/rewrite` | `src/carbide_insert_query/grade_alias_dag/` | `tests/test_grade_alias_dag.py` |
| `coating_compat_gate` | 脆性涂层断续切削拦截与 UTC 半开窗口 `[start, end)` 冲突检出；工件材质俗称→ISO 组归一与全候选批量裁决 | `POST /api/coating/check` / `POST /api/query/rewrite` | `src/carbide_insert_query/coating_compat_gate/` | `tests/test_coating_compat_gate.py` |
| `substitute_planner` | 全候选安全门+工件材质硬过滤、原始全集概率保真排序、稀缺/OOD 噪声拒答与结构化依据回执 | `POST /api/query/rewrite`（`substitute_plan`）/ `CarbideQueryPipeline.resolve_substitute_plan` | `src/carbide_insert_query/substitute_planner/` | `tests/test_substitute_planner.py`、`tests/test_substitute_pipeline.py` |
| `carbide_logit_cal` | 平移 LogSumExp/Softmax 稳定计算与 Helmholtz 自由能 OOD 拒识 | `POST /api/query/rewrite` | `src/carbide_insert_query/carbide_logit_cal/` | `tests/test_carbide_logit_cal.py` |
| `tool_edition_vault` | 涂层词典发布/灰度/回滚、乐观锁与 `config_hash` 广播失效 | `CLI edition` / `POST /api/editions/publish` | `src/carbide_insert_query/tool_edition_vault/` | `tests/test_tool_edition_vault.py` |
| `insert_audit_log` | 哈希链防篡改台账、原子临时文件 JSON 导出与绑定缓存 | `GET /api/audit/receipts` / `POST /api/audit/export` | `src/carbide_insert_query/insert_audit_log/` | `tests/test_insert_audit_log.py` |
| `carbide_eval_probe` | MRR / NDCG@k 离线评测与空相关集/全负桶安全返回状态码 | `CLI eval` / `POST /api/eval/probe` | `src/carbide_insert_query/carbide_eval_probe/` | `tests/test_carbide_eval_probe.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 含全角、零宽字符与 Emoji 的检索词 | 字符清洗后高亮切片与原文错位或字节越界 | 逐字符建立原始字符索引与 UTF-8 字节前缀映射再投影区间 | `src/carbide_insert_query/insert_query_lexer/service.py` | `tests/test_insert_query_lexer.py::TestInsertQueryLexer::test_nfkc_emoji_zero_width_span_alignment` |
| 同义涂层词典含循环引用 | 递归改写栈溢出或路径无限膨胀 | 运行 Tarjan SCC 检测并折叠强连通环为代表元，输出有环诊断并执行受限长度归一化搜索 | `src/carbide_insert_query/grade_alias_dag/service.py` | `tests/test_grade_alias_dag.py::TestGradeAliasDag::test_tarjan_scc_collapses_cyclic_aliases` |
| 时区混用与策略边界时间点叠加 | 相邻时间窗重算或跨时区生效漂移 | 全量转换为 UTC 并按严格半开区间 `[start, end)` 判定，显式报告重叠区间冲突；凭证缓存键绑定 UTC 秒桶，规则过期即重算 | `src/carbide_insert_query/coating_compat_gate/service.py`、`src/carbide_insert_query/insert_audit_log/service.py` | `tests/test_coating_compat_gate.py::TestCoatingCompatGate::test_half_open_utc_boundaries_and_overlap_detection`、`tests/test_substitute_pipeline.py::TestSubstituteReceiptPipeline::test_expired_policy_window_never_reuses_old_receipt` |
| 首位陶瓷牌号被拦后整单拒答漏掉可用刀，或过滤后重归一化抬高弱替补置信度 | 安全漏放、材质错配、置信度虚高、旧回执跨过期窗口复用 | `substitute_planner` 对全候选统一过门控+材质硬门槛，高危牌号全部移出可用位；排序与置信度沿用过滤前全集概率并保留排除依据；无合格替补时返回结构化拒答 | `src/carbide_insert_query/substitute_planner/service.py`、`src/carbide_insert_query/pipeline.py` | `tests/test_substitute_planner.py`、`tests/test_substitute_pipeline.py` |
| 极端大/小 Logits 与分布外噪声词 | 直接指数溢出或对无关输入给出高置信放行 | 先减局部最大值执行 `LogSumExp`，再用温度缩放校准概率与 Helmholtz 自由能阈值拒识 | `src/carbide_insert_query/carbide_logit_cal/service.py` | `tests/test_carbide_logit_cal.py::TestCarbideLogitCal::test_extreme_logits_and_ood_free_energy_rejection` |
| 并发换版写冲突与跨模块陈旧缓存 | 过期版本覆盖现网词典或下游沿用旧改写结果 | SQLite WAL `BEGIN IMMEDIATE` 校验单调版本号，更新 `config_hash` 并广播失效下游三模块缓存 | `src/carbide_insert_query/tool_edition_vault/service.py` | `tests/test_tool_edition_vault.py::TestToolEditionVault::test_optimistic_lock_and_cross_module_invalidation` |
| 评测切片无正相关候选或全负样本 | `ideal_dcg=0` 引发除零崩溃或精度虚高 | 识别空相关集与全负桶并直接归零且返回明确状态码与计数统计 | `src/carbide_insert_query/carbide_eval_probe/service.py` | `tests/test_carbide_eval_probe.py::TestCarbideEvalProbe::test_empty_relevant_and_all_negative_bucket_safe` |

## 4. 核心一致性与工程不变式
- **偏移切片守恒**：对于词法器输出的任意分词，`raw_query[char_start:char_end]` 与 `raw_query.encode("utf-8")[byte_start:byte_end].decode("utf-8")` 严格一致。
- **单调版本与缓存一致性**：`tool_edition_vault` 中每次词典发布、灰度切换或回滚均在 `BEGIN IMMEDIATE` 事务中推进版本号，生成新的 `config_hash`，并触发 `grade_alias_dag`、`coating_compat_gate`、`insert_audit_log` 清除旧 `config_hash` 对应缓存。
- **审计链防篡改与原子导出**：每条拦截与改写凭证通过 `prev_digest` 与规范载荷 SHA-256 串接成不可变审计链，JSON 导出通过临时文件 `fsync` 后 `os.replace` 原子替换落盘。
- **纯标准库模块独立性**：9 个子包间严格保持有向无环依赖，仅经 `contracts.py` 与 `service.py` 衔接（`substitute_planner` 只依赖 `carbide_logit_cal` 与 `coating_compat_gate` 的契约类型，由 `pipeline` 注入裁决结果），任意子包可在无 HTTP 服务环境下独立实例化与测试。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线运行，无第三方运行时依赖，不连接外部网络服务或远程模型权重。
- 词典规模面向典型数千条硬质合金槽型与涂层规则，不涵盖超大规模分布式倒排分片调度或实时 CAM 刀具路径几何干涉仿真。
