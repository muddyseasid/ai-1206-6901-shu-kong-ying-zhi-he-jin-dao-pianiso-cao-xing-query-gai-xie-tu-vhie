> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 数控硬质合金刀片 ISO 槽型俗称查询改写与涂层词典换版 (`carbide_insert_query`)

面向机加工编程员与工艺工程师的硬质合金刀片检索查询理解、ISO 1832 槽型物理归一、脆性涂层断续切削错代拦截与涂层词典灰度换版后端引擎。

全程基于 **Python 3.11 纯标准库**构建（零第三方运行时依赖），提供离线 CLI、SQLite WAL 持久化版本台账与标准库 `ThreadingHTTPServer` JSON API。

## 核心能力

1. **查询词法清洗与字符/字节偏移映射 (`insert_query_lexer`)**
   - 去除零宽字符（`ZWSP`/`BOM`/`Cf`），执行全半角与 NFKC 归一化，并保留每个分词到原始查询字符串 `[char_start, char_end)` 及 UTF-8 `[byte_start, byte_end)` 的精确映射。
2. **ISO 1832 槽型与几何物理归一 (`chipbreaker_norm`)**
   - 解析标准刀片型号（如 `CNMG120408-PM`、`DCMT11T304-MF`）及车间俗称（如 `80度菱形 0.8刀尖`），输出主偏角 `kr`、后角、内切圆 `iC`、厚度与断屑槽工况等级。
3. **同义别名有向图与消环改写树 (`grade_alias_dag`)**
   - 构建牌号与俗称有向别名图，使用 Tarjan SCC 强连通分量折叠消环为有向无环图，再通过长度归一化受限束搜索生成规范改写树，绑定词典 `config_hash` 缓存。
4. **脆性涂层错代阻断与严格半开生效窗 (`coating_compat_gate`)**
   - 拦截将陶瓷（`Al2O3-TiC`/`Si3N4`）、金属陶瓷（`TiCN-Ni`）或厚膜 CVD 脆性牌号错代推荐至断续切削/重粗车场景的请求；策略生效时间统一归一至 UTC 并采用严格半开区间 `[start, end)` 与重叠冲突检测。
5. **断续查刀替补排序与显式拒答回执 (`substitute_planner`)**
   - 首位陶瓷/金属陶瓷牌号被脆性拦截时不再整单拒答：对**全部候选**逐一过同一上下文的涂层门与工件材质硬门槛，输出带依据链的可用替补排序（`substitute_plan.recommendations`），或在无安全材质匹配候选时给出结构化拒答（`REJECTED_NO_SAFE_MATCH` / `REJECTED_OOD`）。
   - 触发断续脆性拦截后，所有 `blocked` 高危牌号（含被拦首位之外的陶瓷/金属陶瓷/厚膜 CVD/CBN 与窗口冲突候选）一律进入 `excluded`，不得留在可用位；替补必须命中 `grade_profiles.recommended_materials`（支持 `ISO-P/M/K/S/H/N` 与 45号钢、不锈钢、铸铁等车间材质俗称归一）。
   - 替补置信度沿用**过滤前完整候选集**的温度缩放概率并保持原序，绝不对幸存子集重归一化，避免删除高危首位后弱替补置信度被抬高（0.069 不会变成 ~0.97）；OOD 噪声在候选极少/单候选时仍拒答，±500/±800 极端分值经平移稳定计算，NaN/Inf 干净返回 400。
   - 审计凭证缓存键绑定评估时刻（UTC 秒桶）与工件材质：放行/拦截规则过期或材质变化即重算，拒绝沿用旧回执。
6. **数值稳定 Logit 校准与自由能 OOD 拒识 (`carbide_logit_cal`)**
   - 采用局部极值平移 `LogSumExp` / 温度缩放 `Softmax` 稳定处理 `±500` 量级 logits，结合 Helmholtz 自由能阈值对分布外噪声查询实施显式拒识。
7. **涂层词典换版、灰度与回滚 (`tool_edition_vault`)**
   - 基于 SQLite WAL + `BEGIN IMMEDIATE` 单调版本号乐观锁执行词典发布、灰度流量切换与回滚；每次变更生成确定性 `config_hash` 并向 `grade_alias_dag`、`coating_compat_gate`、`insert_audit_log` 广播失效旧缓存。
8. **防篡改拦截台账与原子导出 (`insert_audit_log`)**
   - 维护 SHA-256 哈希链审计台账，支持全链完整性校验、按 `config_hash` 绑定且含时间/材质上下文维度的凭证缓存以及临时文件 `fsync + os.replace` 原子 JSON 导出。
9. **离线改写评测探针 (`carbide_eval_probe`)**
   - 计算 MRR、NDCG@k 与 Recall@k，针对无相关正例查询与全负样本评测桶提供零除安全保护与明确状态码。

## 目录结构

```text
configs/                 # 策略阈值与初始涂层/槽型词典种子配置
docs/                    # DESIGN.md（架构设计）与 SPEC.md（数据契约与公式）
sample_data/             # 含脏字符、环形别名、重叠时间窗与空正例的真实样例
src/carbide_insert_query/
  ├── __init__.py
  ├── wal_store.py       # SQLite WAL 持久化与原子 JSON 写入
  ├── pipeline.py        # 多模块编排管线与缓存失效广播连线
  ├── server.py          # 标准库 ThreadingHTTPServer 与纯路由分发器
  ├── cli.py             # argparse 命令行入口（demo / degraded / rewrite / edition / eval / audit）
  ├── insert_query_lexer/
  ├── chipbreaker_norm/
  ├── grade_alias_dag/
  ├── coating_compat_gate/
  ├── substitute_planner/        # 全候选安全/材质硬门槛、替补排序与拒答回执
  ├── carbide_logit_cal/
  ├── tool_edition_vault/
  ├── insert_audit_log/
  └── carbide_eval_probe/
tests/                   # 9 个模块单测套件 + 端到端回归（unittest，共 77 例）
```

## 快速运行

### 本地运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 演示与退化场景

```bash
# 运行标准查询改写、词典换版与缓存传播演示
PYTHONPATH=src python3 -m carbide_insert_query.cli demo

# 运行脏输入、环形别名、±500 logits、OOD 拒识与乐观锁冲突演示
PYTHONPATH=src python3 -m carbide_insert_query.cli degraded
```

### 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m carbide_insert_query.server --host 0.0.0.0 --port 8000
```

或通过 Docker Compose 一键启动（宿主机映射 `19401:8000`）：

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19401/healthz
curl -s http://127.0.0.1:19401/routes
```
