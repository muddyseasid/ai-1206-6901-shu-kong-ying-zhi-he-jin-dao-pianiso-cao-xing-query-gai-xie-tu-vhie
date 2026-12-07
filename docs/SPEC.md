# 接口与数据契约规范 (`carbide_insert_query`)

## 1. 核心数据契约

### 1.1 词法清洗输出 (`LexedToken` / `LexerResult`)
- `raw_query: str`：原始输入文本（UTF-8）。
- `normalized_query: str`：剥离零宽控制符（`\u200b`..`\u200d`、`\ufeff`、`\u2060`、Unicode `Cf`）并经全半角及 NFKC 展开的检索串。
- `tokens: tuple[LexedToken, ...]`：每个分词包含 `text`、`normalized`、`category`、`char_start`、`char_end`、`byte_start`、`byte_end`。
- 不变量：`raw_query.encode("utf-8")[byte_start:byte_end].decode("utf-8") == raw_query[char_start:char_end]`。

### 1.2 ISO 1832 槽型物理规约 (`NormalizedInsertSpec`)
- 解析标准代号 `[Shape][Clearance][Tolerance][Clamping][Size(2)][Thickness(2)][CornerRadius(2)][-Chipbreaker]`。
- 字段：`iso_code`, `shape_angle_deg`, `approach_angle_kr_deg`, `clearance_angle_deg`, `inscribed_circle_mm`, `thickness_mm`, `nose_radius_mm`, `duty_class` (`FINISHING`/`MEDIUM`/`ROUGHING`/`HEAVY_ROUGHING`), `warnings`。

### 1.3 改写有向图与消环 (`RewriteTree`)
- Tarjan SCC 强连通分量缩点：若 SCC 节点数大于 1 或存在自环，则按最高优先级和字典序择一代表元，记录 `CycleDiagnostic(members, broken_edges)`。
- 长度归一化束搜索得分：`norm_score = sum_log_weight / (path_len ** alpha)`，默认 `alpha = 0.65`，受限于 `max_depth` 与 `beam_width`。
- 缓存键：`(normalized_term, config_hash)`。

### 1.4 脆性涂层拦截与时间窗口 (`CoatingGateDecision`)
- 脆性类别：`CERAMIC`、`CERMET`、`THICK_CVD`、`CBN`；冲击切削工况：`INTERRUPTED`、`HEAVY_INTERRUPTED`、`SLOTTING_IMPACT`。
- 生效窗口：`start_utc <= eval_time_utc < end_utc`（严格左闭右开半开区间）；所有带偏移时间戳统一换算至 UTC，缺失时区信息的原始时间戳显式报错。
- 重叠冲突：同 `(coating_class, cut_mode)` 下存在交集非空的规则窗口时，标记 `OVERLAP_CONFLICT` 并输出冲突规则对。

### 1.5 数值稳定校准与自由能拒识 (`CalibrationResult`)
- 对数求和指数：`LogSumExp(z) = m + log(sum(exp(z_i - m)))`，其中 `m = max(z)`，保证输入 `[-500, 500]` 不发生上溢/下溢，相对 `decimal.Decimal` 高精度基准绝对误差 `< 1e-6`。
- 温度缩放概率：`p_i = exp((z_i - m) / T) / sum(exp((z_j - m) / T))`，`T > 0`。
- Helmholtz 自由能：`F(z; T) = -T * LogSumExp(z / T)`。若 `F > free_energy_threshold` 或 `max(p) < min_top_probability`，置 `is_ood = True` 并拒识。

### 1.6 词典版本库与缓存广播 (`EditionState`)
- SQLite WAL + `BEGIN IMMEDIATE` 校验 `expected_version == active_version`；版本过期抛出 `StaleEditionCommitError`。
- 确定性指纹：`config_hash = sha256(canonical_json(payload))[:16]`。
- 灰度路由：对 `sha256(request_id)[:8]` 取 32 位整数除以 `0xFFFFFFFF`，小于 `canary_ratio` 则路由灰度版。
- 失效广播：版本变更同步触发 `grade_alias_dag`、`coating_compat_gate`、`insert_audit_log` 清除旧缓存并记录 `cache_invalidation_log`。

### 1.7 防篡改审计台账 (`AuditReceipt`)
- `entry_digest = sha256(prev_digest + "|" + canonical_json(receipt_body))`。
- 导出接口使用同目录临时文件写入、`flush` + `os.fsync` 后 `os.replace` 原子覆盖目标路径。

### 1.8 离线评测状态码 (`EvalReport`)
- `EVAL_OK`：常规含正相关样本切片，计算 `MRR`、`NDCG@k`、`Recall@k`。
- `EMPTY_RELEVANT_SET`：单条查询无正相关标准答案，该条 `MRR = 0.0`、`NDCG = 0.0` 且不引发除零异常。
- `EMPTY_PREDICTIONS`：模型输出为空但存在正相关文档，记零命中。
- `ALL_NEGATIVE_BUCKET`：整切片均无正相关样本，`valid_query_count == 0`，整体返回 `ALL_NEGATIVE_BUCKET` 与假阳性计数。

### 1.9 可用替补排序与拒答回执 (`SubstitutePlan`，schema `substitute_plan/v1`)
断续切削查询的首位候选被脆性拦截时，管线不再整单丢弃，而是对**全部候选**按同一请求上下文（`cut_mode`、归一至 UTC 的 `eval_time_utc`、`config_hash`、`workpiece_group`）执行涂层门裁决与材质核验，产出 `substitute_plan` 并写入审计凭证 `payload.substitute_plan`；响应顶层同时暴露 `substitutes` / `substitute_grades` / `substitute_outcome`。

- 结局枚举 `outcome`：
  - `RANKED_SUBSTITUTES`：至少一个候选通过全部硬门槛，`recommendations` 为按原始校准概率降序的可用替补排序；
  - `REJECTED_OOD`：整条查询经 `CalibrationResult.is_ood` 判定为分布外噪声（候选数为 1 或极少同样适用），不产出任何推荐；
  - `REJECTED_NO_SAFE_MATCH`：无候选幸存，`rejection.reason_code` 取 `ALL_CANDIDATES_BLOCKED_BY_BRITTLE_GATE` / `NO_MATERIAL_MATCHING_SAFE_GRADE` / `NO_ELIGIBLE_SUBSTITUTE` / `NO_RANKED_SUBSTITUTE_AFTER_LIMIT` 之一，并附中文依据 `message` 与计数。
- 硬门槛（按序）：
  1. **OOD 拒识**：复用 1.5 的稳定校准与自由能/置信度阈值；极端 logits（含 ±500、±800 及更大有限值）只经局部极值平移的 `LogSumExp` 路径计算；NaN/Inf 输入由校准器抛 `CalibrationError`（HTTP 映射 400），不得因溢出变成推荐。
  2. **安全门**：任一候选的 `CoatingCheckResult.blocked == true`（生效 BLOCK 窗口、`OVERLAP_CONFLICT`、或脆性类别 × 冲击工况的内在兜底拦截）一律以 `exclusion_stage=SAFETY_GATE` 进入 `excluded`；只要本请求触发过脆性拦截（`interception_triggered=true`），`recommendations` 中不得保留任何高危涂层类别或被拦牌号。
  3. **工件材质**：`workpiece_group` 与牌号 `recommended_materials` 均已知时，材质组不在推荐表内的候选以 `exclusion_stage=MATERIAL_MISMATCH` 排除；门规则的 `replacement_grade` 仅作为 `trigger.safe_replacement_grade_hint` 依据，不能凌驾材质硬门槛。工件组或材质表缺失时 `material_match=null`（`MATERIAL_UNVERIFIED`），不臆造匹配。
  4. **排序与置信度保真**：排序沿用过滤前完整候选集的温度缩放概率序（`CalibrationResult.ranked_candidates`）；每条替补的 `calibrated_probability` 是**原始全集概率**，并标记 `probability_basis=FULL_CANDIDATE_TEMPERATURE_SOFTMAX_NOT_RENORMALIZED`。禁止在过滤后的幸存子集上重新 softmax——删除被拦首位后重归一化会把弱替补（如 0.069）抬高到约 0.97。
  5. **截断留痕**：`max_recommendations`（默认 5，`0` 表示不限）之外的合格候选以 `exclusion_stage=RANK_LIMIT` 记录。
- 每条 `recommendations[]` 含 `rank`、`original_rank`、`candidate`（`<iso_code>::<GRADE>`）、`grade`、`raw_logit`、`calibrated_probability`、`coating_class`、`gate_action/gate_reason_code/matched_rule_id`、`material_match`、`recommended_materials` 与 `selection_reasons` 依据链；每个 `excluded[]` 含 `exclusion_stage/reason_code/detail` 及门裁决快照；`trigger` 记录原始排名最高的被拦候选及其规则/窗口/冲突依据。
- **回执缓存上下文绑定（放行规则过期不得沿用旧回执）**：`InsertAuditLogService` 内存凭证缓存键由 `(raw_query, cut_mode, config_hash)` 扩展为 `(raw_query, cut_mode, config_hash, eval_time_bucket_utc_second, workpiece_group_upper)`。评估时刻越过规则严格半开窗 `[start, end)` 边界（规则过期/换段）或工件材质不同，即为不同缓存键，必须重算并落新凭证；换版广播仍按缓存键下标 `[2]`（`config_hash`）清除旧哈希凭证。三参数旧签名与既有调用方保持兼容。
- **工件材质归一** `normalize_workpiece_group(raw_group, query_text="")`：识别显式 `ISO-P/M/K/S/H/N`（兼容 `ISO_P`、`ISO P` 与大小写）及车间俗称（45号钢/碳钢/合金钢/钢件→`ISO-P`；不锈钢→`ISO-M`；铸铁/球墨铸铁/生铁→`ISO-K`；钛合金/高温合金/镍基→`ISO-S`；铝合金/铜/有色金属→`ISO-N`；淬硬钢/模具钢/工具钢→`ISO-H`）。显式结构化字段优先于查询文本；无法映射的显式值原样大写透传，使严格材质成员校验安全失败。

## 2. HTTP JSON API 契约
- `GET /healthz`：服务存活与当前词典 `active_version` / `config_hash`。
- `GET /routes`：路由表与方法清单。
- `POST /api/query/rewrite`：完整查询解析、槽型归一、改写树、涂层拦截、置信校准、**全候选替补排序/拒答回执（`substitute_plan`，见 1.9）**与审计落盘；请求体支持 `workpiece_group`（ISO 组或中文材质俗称）、带时区的 `eval_time_utc`、`candidate_logits` 与 `use_receipt_cache`。
- `POST /api/geometry/normalize`：单独执行 ISO 槽型物理规约。
- `POST /api/coating/check`：单独执行脆性涂层与半开时间窗校验（`workpiece_group` 同样经过材质归一）。
- `GET /api/editions/state`：查询当前主版本、灰度版本与失效日志。
- `POST /api/editions/publish`：乐观锁发布新词典版本。
- `POST /api/editions/canary`：启停或调整灰度比例。
- `POST /api/editions/rollback`：回滚至历史版本。
- `GET /api/audit/receipts`：查询凭证列表与哈希链校验结果（凭证 `payload.substitute_plan` 即替补排序/拒答及其依据）。
- `POST /api/audit/export`：原子导出 JSON 凭证包。
- `POST /api/eval/probe`：运行离线 MRR / NDCG@k 评测探针。
