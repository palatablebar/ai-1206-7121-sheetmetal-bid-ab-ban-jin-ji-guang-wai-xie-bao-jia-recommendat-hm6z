# 钣金激光外协报价推荐互斥分流与首件超差率熔断系统设计文档

## 1. 项目定位与核心目标

- 应用领域：AI/ML - 搜索与推荐（外协报价策略在线 A/B 实验分流与制造质量自动护栏）
- 工程定位：采用 Python 3.11 纯标准库实现八个职责解耦的业务子包，以 SQLite WAL `BEGIN IMMEDIATE` 事务乐观锁和 `config_hash` 广播失效机制串联互斥分流、SRM/Welford 统计探针、自由能熔断网关与 SHA-256 哈希链台账。
- 目标场景：非标设备采购员在发起钣金激光切割与折弯外协询价时，系统根据板厚、材质与公差等级在多互斥实验域和正交层之间分配唯一报价推荐策略，并在检测到首件折弯超差率飙升、交期违约或分布外（OOD）异常询价流时自动熔断回切至安全对照组。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `laser_req_router` | 解析询价参数、物理工艺包线检查与 SHA-256 盐值分桶 | `CLI assign` / `POST /api/ab/assign` | `src/sheetmetal_bid_ab/laser_req_router/service.py` | `tests/test_laser_req_router.py` |
| `bend_mutex_matrix` | 互斥域优先级仲裁、UTC 半开窗口校验、Hamilton 基点守恒与缓存 | `POST /api/ab/assign` / `GET /api/exp/state` | `src/sheetmetal_bid_ab/bend_mutex_matrix/service.py` | `tests/test_bend_mutex_matrix.py` |
| `srm_quote_probe` | 卡方样本比例失衡检测与 Welford 单趟超差方差计算 | `CLI breaker` / `POST /api/ab/guardrail` | `src/sheetmetal_bid_ab/srm_quote_probe/service.py` | `tests/test_srm_quote_probe.py` |
| `tolerance_breaker_gate` | 熔断回切状态机、平移 LogSumExp/Softmax 与自由能 OOD 拒识 | `CLI breaker` / `POST /api/ab/trip` | `src/sheetmetal_bid_ab/tolerance_breaker_gate/service.py` | `tests/test_tolerance_breaker_gate.py` |
| `bid_uplift_eval` | 报价采纳率 Uplift、Wilson/Newcombe 区间与空桶/零超差区分 | `CLI eval` / `POST /api/eval/uplift` | `src/sheetmetal_bid_ab/bid_uplift_eval/service.py` | `tests/test_bid_uplift_eval.py` |
| `sheet_exp_registry` | SQLite WAL 乐观锁发版/熔断/回切及三下游 `config_hash` 失效广播 | `POST /api/exp/publish` / `POST /api/exp/rollback` | `src/sheetmetal_bid_ab/sheet_exp_registry/service.py` | `tests/test_sheet_exp_registry.py` |
| `fab_ab_ledger` | SHA-256 哈希链审计台账与 `fsync + os.replace` 原子 JSON 导出 | `GET /api/ledger/chain` | `src/sheetmetal_bid_ab/fab_ab_ledger/service.py` | `tests/test_fab_ab_ledger.py` |
| `laser_guard_eval` | 离线互斥隔离零污染核验、OOD 召回核验与空桶护栏核验 | `CLI eval` | `src/sheetmetal_bid_ab/laser_guard_eval/service.py` | `tests/test_laser_guard_eval.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 同一询价同时命中多条实验规则 | 按规则加载顺序覆盖导致分流结果漂移 | 统一按 `(-priority, experiment_id, rule_id)` 显式排序仲裁并记录被抑制规则 | `src/sheetmetal_bid_ab/bend_mutex_matrix/service.py` | `tests/test_bend_mutex_matrix.py` |
| 规则生效时间窗端点重合或重叠 | 边界时刻重复计入或两实验同时生效造成污染 | 统一解析为 UTC 半开区间 `[start, end)`，用 `a_start < b_end and b_start < a_end` 判定重叠 | `src/sheetmetal_bid_ab/bend_mutex_matrix/service.py` | `tests/test_bend_mutex_matrix.py` |
| 分数比例转整数基点出现尾差 | 各桶基点加和偏离 `10000` 造成流量黑洞 | 采用 `Decimal` 精度 Hamilton 最大余额法分配并断言总和严格等于 `10000` | `src/sheetmetal_bid_ab/bend_mutex_matrix/service.py` | `tests/test_bend_mutex_matrix.py` |
| 极端风险分值引发指数上溢或下溢 | Softmax 与 LogSumExp 计算出现 `inf` 或 `NaN` | 先除以温度再减去局部最大值 `max(z/T)` 后计算指数与对数和 | `src/sheetmetal_bid_ab/tolerance_breaker_gate/service.py` | `tests/test_tolerance_breaker_gate.py` |
| 高基准偏移与零方差超差率序列 | 朴素平方和相减产生负方差或零方差除零异常 | 采用 Welford 单趟在线归约并将 `eps` 置于 `sqrt(max(0, var) + eps)` 内部 | `src/sheetmetal_bid_ab/srm_quote_probe/service.py` | `tests/test_srm_quote_probe.py` |
| 分布外材料或平缓高熵 logits | 未经约束的置信度放行导致异常询价误入实验桶 | 结合物理工艺包线校验与 Helmholtz 自由能阈值双重拒识 OOD 流量 | `src/sheetmetal_bid_ab/tolerance_breaker_gate/service.py` | `tests/test_tolerance_breaker_gate.py` |
| 空样本桶与零超差桶混为一谈 | `0/0` 除零崩溃或误将未曝光桶当作零缺陷优胜桶 | 显式区分 `EMPTY_BUCKET`、`ZERO_DEFECT_BUCKET` 与 `ZERO_OUTCOME_BUCKET` | `src/sheetmetal_bid_ab/bid_uplift_eval/service.py` | `tests/test_bid_uplift_eval.py` |
| 并发发版与缓存陈旧复用 | 陈旧请求覆盖新快照或下游沿用旧 `config_hash` 缓存 | SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_version` 并向三下游广播清除缓存 | `src/sheetmetal_bid_ab/sheet_exp_registry/service.py` | `tests/test_sheet_exp_registry.py` |

## 4. 核心一致性与工程不变式

- **单调版本与配置哈希传播一致性**：任何策略发版、熔断或回切均在 `BEGIN IMMEDIATE` 事务内校验单调版本号并生成新 `config_hash`，随即同步清空 `bend_mutex_matrix`、`tolerance_breaker_gate` 与 `fab_ab_ledger` 的内存缓存，保证无陈旧规则复用。
- **批不变性与哈希确定性**：`laser_req_router` 对每条询价独立计算 `SHA-256(layer_salt + ":" + routing_key)` 槽位，不引入跨请求全局统计量，确保单条调用与混合拼批结果逐条严格一致。
- **台账不可篡改与原子落盘**：审计台账每条记录均串联前驱哈希并覆盖 `config_hash`，导出 JSON 时执行临时文件 `flush + os.fsync + os.replace`，避免半截文件损坏。

## 5. 当前范围与运行边界

- 纯 Python 3.11 标准库离线自足运行，不依赖第三方包、外部数据库或远程权重。
- 当前材质与工艺范围限定为工业常见钣金激光折弯外协品类（`SUS304`、`AL5052`、`Q235`，默认板厚 `0.5–25.0 mm`，公差 `IT7–IT13`，交期 `1–60` 天），超出范围的请求将触发包线或 OOD 保护。
