# `sheetmetal_bid_ab` 数据契约与数值规格说明

## 1. 核心数据契约

### 1.1 激光折弯外协询价输入 (`LaserRfqRequest`)

| 字段 | 类型 | 约束与归一化规则 | 说明 |
|---|---|---|---|
| `rfq_id` | `str` | 非空字符串 | 采购单询价唯一编号 |
| `buyer_id` | `str` | 非空字符串 | 非标设备采购员账号（默认粘性分流键） |
| `material` | `str` | 归一化为 `SUS304` / `AL5052` / `Q235`（支持 `304`/`SS304`/`5052`/`Q235B` 别名） | 钣金原材料牌号 |
| `thickness_mm` | `float` | 有限正实数，标准包线 `[0.5, 25.0]` | 板材厚度（毫米） |
| `it_grade` | `int` / `str` | 支持 `7..13` 或 `"IT7".."IT13"`，统一解析为 `it_grade_num` | ISO 折弯尺寸公差等级 |
| `lead_days` | `int` | 整数，标准包线 `[1, 60]` | 要求交期（天） |
| `bend_count` | `int` | 整数 `>= 0`，默认 `1` | 折弯道数 |
| `sheet_area_m2` | `float` | 有限正实数，默认 `1.0` | 展开下料面积（平方米） |

### 1.2 流量单位与基点守恒

- 所有实验域与正交层的总流量固定为 `total_bps = 10000` 基点（即 `100.00%`）。
- 槽位计算：`slot_bps = int.from_bytes(sha256(f"{layer_salt}:{routing_key}").digest()[:8], "big") % total_bps`，严格落在 `[0, 10000)`。
- 权重转换采用 `Decimal` 精度 Hamilton 最大余额法：先按 `floor(w_i / sum(w) * total_bps)` 取整，再按小数余数降序、桶名升序依次补足余差，保证 $\sum_i \text{bps}_i = 10000$。

## 2. 数学公式与数值容限

### 2.1 UTC 半开生效窗与冲突判定

- 实验规则时间窗定义为左闭右开区间 $[t_{\text{start}}, t_{\text{end}})$，要求 $t_{\text{start}} < t_{\text{end}}$。
- 时刻 $t$ 命中条件：$t_{\text{start}} \le t < t_{\text{end}}$。
- 两区间 $A=[a_0, a_1)$ 与 $B=[b_0, b_1)$ 存在重叠当且仅当 $a_0 < b_1 \land b_0 < a_1$；相邻相接区间 $[t_0, t_1)$ 与 $[t_1, t_2)$ 判定为不重叠。

### 2.2 卡方 SRM 检验与 Welford 方差归约

- 卡方统计量：$\chi^2 = \sum_{k=1}^{K} \frac{(O_k - E_k)^2}{E_k}$，其中 $E_k = N \cdot \frac{w_k}{\sum_j w_j}$，自由度 $\nu = K - 1$。
- $p$-值由正则化不完全伽马函数 $Q(\nu/2, \chi^2/2)$ 精确求解（低于 $a + 1$ 采用幂级数，其余采用修正 Lentz 连分式，收敛精度 $10^{-14}$）。
- Welford 单趟在线更新：
  $$\delta_n = x_n - \mu_{n-1}, \quad \mu_n = \mu_{n-1} + \frac{\delta_n}{n}, \quad M_{2,n} = M_{2,n-1} + \delta_n (x_n - \mu_n)$$
  总体方差 $\sigma^2 = \max(0, M_{2,n} / n)$，标准差 $\sigma_{\varepsilon} = \sqrt{\sigma^2 + \varepsilon}$（默认 $\varepsilon = 10^{-12}$）。

### 2.3 平移 LogSumExp、温度缩放 Softmax 与自由能 OOD

- 令 $m = \max_i (z_i / T)$，温度 $T > 0$：
  $$\text{LSE}(z; T) = m + \ln \sum_i \exp\left(\frac{z_i}{T} - m\right), \quad p_i = \frac{\exp(z_i/T - m)}{\sum_j \exp(z_j/T - m)}$$
- 在极端输入（如 $z_i \in [-500, +500]$）下，相对高精度 `Decimal`（70 位有效数字）参考基线的绝对误差容限 `< 1e-6`。
- Helmholtz 自由能：$E(z; T) = -T \cdot \text{LSE}(z; T)$。当 $E(z; T) > \tau_{\text{OOD}}$（默认 `-2.2`）或物理工艺包线不满足时，标记 `is_ood = true` 并执行 `REJECT_OOD`。

### 2.4 采纳率 Uplift 与空桶/零超差语义

- 空样本桶（`sample_count == 0`）：`bucket_status = "EMPTY_BUCKET"`，采纳率、超差率与置信区间均返回 `null`，不参与 `0/0` 运算。
- 非空零采纳桶（`sample_count > 0, adopted_count == 0`）：`bucket_status = "ZERO_OUTCOME_BUCKET"`，`adoption_rate = 0.0` 并正常计算 Wilson 置信区间。
- 非空零超差桶（`sample_count > 0, mean_defect == 0.0`）：`defect_status = "ZERO_DEFECT_BUCKET"`，`first_article_defect_rate = 0.0`。

## 3. 错误码与 HTTP 状态映射

| HTTP 状态 | 错误码示例 | 触发条件 |
|---|---|---|
| `400` | `MALFORMED_JSON`, `INVALID_MATERIAL`, `NON_POSITIVE_VALUE`, `EMPTY_LOGITS`, `UNKNOWN_ROUTE` | 非法 JSON、缺失必填字段、越界输入或未知路由 |
| `409` | `STALE_VERSION_CONFLICT` | `publish` / `trip` / `rollback` 携带的 `expected_version` 或 `expected_config_hash` 与数据库当前生效版本不一致 |
