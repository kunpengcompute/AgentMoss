# boostkit Console 定制范围

本文件说明 boostkit 交付包的 agent / scenario 范围配置。

## 两个概念，别混

| 配置 | 作用 |
|---|---|
| `agent_moss/edition_scope.json` | **白名单**：最多允许加载哪些 agent / scenario；超出范围直接拒绝 |
| `AGENT_MOSS_SCENARIO` 环境变量 | **实际启用**哪些场景；只在这里列出的才加载 |

引擎按下式取交集：

```text
实际加载的场景 = AGENT_MOSS_SCENARIO 中列出的 ∩ edition_scope.json 允许的
```

所以 scope 里列了 `cloud`、`endpoint` **不等于**它们会生效——没在
`AGENT_MOSS_SCENARIO` 里出现就不会加载。

## 交付包里的默认 scope

```json
{
  "agents": ["clawpartner"],
  "scenarios": ["bank", "cloud", "endpoint"]
}
```

保留三个场景是为了**同一个包适配不同部署形态**：客户按实际环境设置
`AGENT_MOSS_SCENARIO` 即可，不需要再改 scope 文件。

## L1-only 部署（沙箱形态）

场景：只用 `bank`，不启用 cloud / endpoint。

```bash
export AGENT_MOSS_SCENARIO=bank
export AGENT_MOSS_DISABLE_LLM=1              # 关 L3
export AGENT_MOSS_DISABLE_LOGIC_RULES=1      # 关 L2
```

Console 的「场景定制」页只显示 `bank`。

## 全能力部署（本体形态）

场景：`bank` 必选，再按部署形态叠加 `cloud`（云侧）或 `endpoint`（端侧）。

| 部署形态 | 环境变量 |
|---|---|
| 云侧 | `AGENT_MOSS_SCENARIO=bank,cloud` |
| 端侧 | `AGENT_MOSS_SCENARIO=bank,endpoint` |

Console 会显示 `bank` 和对应形态的场景（`cloud` 或 `endpoint`）。

> 从 0.17.43 起，`edition_scope.json` 同时控制引擎加载与 Console 展示：
> 只显示 scope 允许的 agent / scenario，不需要再手改
> `agent_moss_runtime.json` 删除其他分区。范围外的增删改接口返回 404。

## 切换部署形态时

只改 `AGENT_MOSS_SCENARIO` 并重启，**不需要**改 `edition_scope.json`。

## 启动命令

见同目录 [`启动命令与环境变量.md`](启动命令与环境变量.md)。
