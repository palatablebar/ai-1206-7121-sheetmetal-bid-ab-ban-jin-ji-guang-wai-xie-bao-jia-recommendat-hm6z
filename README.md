> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# `sheetmetal_bid_ab` — 钣金激光外协报价推荐互斥分流与首件超差率熔断引擎

基于 Python 3.11 纯标准库构建的后端分流与护栏系统，面向非标设备采购员的钣金激光折弯外协报价推荐场景（材料 `SUS304` / `AL5052` / `Q235`、板厚 mm、ISO 公差等级 `IT7`–`IT13`、交期天数），实现确定性互斥正交分流、样本比例失衡（SRM）与 Welford 超差波动监测、自由能分布外（OOD）拒识、自动熔断回切与 SHA-256 哈希链台账。

## 核心能力与子包架构

- `laser_req_router`：解析并规范化激光折弯外协询价请求，执行物理工艺包线校验，采用 SHA-256 盐值确定性哈希分桶，单条分流与拼批结果完全一致。
- `bend_mutex_matrix`：管理互斥实验域与正交层，按显式优先级完成顺序无关的冲突仲裁；严格按 UTC 半开区间 `[start, end)` 校验生效窗与重叠冲突；通过 Hamilton 最大余额法保障桶权重之和精确守恒 `10000` 基点，并绑定 `config_hash` 缓存。
- `srm_quote_probe`：纯标准库精确不完全伽马函数计算卡方 SRM 检验 p 值，同时以单趟 Welford 在线归约统计首件折弯超差率均值与方差（`eps` 置于开方内部防零方差除零与大常数偏移负方差）。
- `tolerance_breaker_gate`：驱动 `ARMED -> TRIPPED -> HALF_OPEN -> ROLLED_BACK` 熔断回切状态机；采用最大值平移 LogSumExp 与温度缩放 Softmax 稳定处理极端风险分值，并通过 Helmholtz 自由能阈值拒识异常 OOD 报价流，绑定 `config_hash` 缓存。
- `bid_uplift_eval`：计算各实验桶报价采纳率 Uplift、Wilson / Newcombe 置信区间与首件良率折算净收益，严格区分空样本桶（`EMPTY_BUCKET`）与零超差/零采纳桶（`ZERO_DEFECT_BUCKET` / `ZERO_OUTCOME_BUCKET`）。
- `sheet_exp_registry`：基于 SQLite WAL（`sheet_wal_db.py`）`BEGIN IMMEDIATE` 乐观锁执行实验配置发布、熔断与回切（拒绝陈旧版本号提交），同步更新 `config_hash` 并广播失效三个下游缓存。
- `fab_ab_ledger`：SHA-256 哈希链防篡改审计台账，绑定 `config_hash` 缓存，支持 `fsync + os.replace` 原子 JSON 导出。
- `laser_guard_eval`：离线核验互斥域单次暴露零交叉污染、批量分流不变性、OOD 拒判召回率与空桶/零超差护栏语义。

## 快速运行（零第三方依赖）

```bash
# 运行全套单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行健康演示与退化熔断场景
PYTHONPATH=src python3 -m sheetmetal_bid_ab.cli demo
PYTHONPATH=src python3 -m sheetmetal_bid_ab.cli degraded

# 单条询价分流与离线护栏评估
PYTHONPATH=src python3 -m sheetmetal_bid_ab.cli assign --material SUS304 --thickness-mm 2.0 --it-grade IT8 --lead-days 5
PYTHONPATH=src python3 -m sheetmetal_bid_ab.cli breaker
PYTHONPATH=src python3 -m sheetmetal_bid_ab.cli eval

# 启动 HTTP JSON API 服务（容器映射 19621 -> 8000）
PYTHONPATH=src python3 -m sheetmetal_bid_ab.server --host 0.0.0.0 --port 8000
```

## HTTP API 路由清单

- `GET /healthz`：服务健康检查与当前生效版本号/`config_hash`/熔断状态
- `GET /routes`：路由目录清单
- `POST /api/ab/assign`：单条或批量询价互斥分流与 OOD 拦截
- `POST /api/ab/guardrail`：SRM 卡方检验、Welford 方差统计与熔断评估
- `POST /api/ab/trip`：显式触发或恢复熔断状态机（需乐观锁版本号）
- `GET /api/exp/state`：查询当前实验快照、版本历史与窗口重叠冲突
- `POST /api/exp/publish`：发布新实验策略与权重配置（需乐观锁版本号）
- `POST /api/exp/rollback`：回切至指定历史验证快照
- `POST /api/eval/uplift`：计算采纳率 Uplift、置信区间与空桶/零超差核验
- `GET /api/ledger/chain`：校验并返回 SHA-256 哈希链审计台账
