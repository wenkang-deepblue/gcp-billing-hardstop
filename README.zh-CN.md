# GCP Billing Hardstop

[English](README.md) | **简体中文**

这是给 Google Cloud 用的自动熔断器：预算一到，Cloud Run 函数就**把项目和结算账号解绑**，泄漏的 API 密钥或失控的 AI Agent 都没法继续花钱。

它基于 Google 官方教程[《通过通知停用结算》](https://docs.cloud.google.com/billing/docs/how-to/disable-billing-with-notifications)，并按实际使用的需要做了加固：带权限自检的模拟模式、按预算 ID 限定范围、重复通知也能安全处理、赠金保护方案、熔断触发或链路故障时的告警，以及经过实际验证的恢复步骤。

## 为什么需要它

预算提醒只会发邮件。如果密钥在你睡觉时泄漏，或者某个自主 Agent（OpenClaw、AutoGPT 之类）陷入循环、不停调用大模型 API，等你看到邮件时，账单可能已经涨了几千美元。个人开发者和小团队需要的是一个会**动手**的机制，而不只是提醒。

从 2026 年 10 月起，Google Cloud 也为少数服务提供了原生的**支出上限**（spend cap，见[多层防护](#多层防护)）。对 AI 类 API 来说，它是反应最快的一层，但每个上限只能管一个项目里的一个服务。本项目仍然是**整个项目的兜底**：它会停掉所有服务，包括 Compute Engine、Cloud SQL、存储，以及支出上限覆盖不到的任何服务。

## 工作原理

```text
Cloud Billing 预算 ──（每天多次）──▶ Pub/Sub 主题 ──▶ Cloud Run 函数 ──▶ Cloud Billing API
                                                       stop_billing()      解绑项目
```

1. **预算**每天会多次向 Pub/Sub 主题发送当前状态，即使没有任何花费也会发。
2. **函数** `stop_billing()` 解析每一条通知。当 `costAmount >= budgetAmount` 时，把项目和结算账号解绑；在[结算账号模式](#保护一个项目还是整个结算账号)下，则解绑这个结算账号下的所有项目。
3. 项目没有了结算账号，Google 就会停掉项目里的付费服务，包括这个函数自己。

`main.py` 在官方示例的基础上增加了：

| 功能 | 作用 |
|---|---|
| 默认 `SIMULATE_DEACTIVATION=true`，并带**权限自检** | 演练时就能知道服务账号能不能真的解绑，而不是等到真出事才发现。 |
| `EXPECTED_BUDGET_ID` | 只响应你指定的预算。预算 ID 是唯一的，显示名称则可能重名或被改掉。 |
| `PROTECT_SCOPE=billing_account` | 保护多个项目共用的赠金：解绑结算账号下的所有项目，你排除的项目除外。 |
| 幂等 | 通知「至少送达一次」，可能重复，也可能乱序。每次解绑前都会先查一次结算状态。 |
| 只重试有可能成功的情况 | 格式错误的消息只记日志、不重试；API 错误和权限错误会抛出，让 Pub/Sub 重试。 |
| 结构化日志，日志消息保持稳定 | `monitoring/` 里的[告警策略](#第-9-步设置告警)就是按这些消息匹配的。 |
| `scripts/deploy.sh` | 一条命令建好服务账号、主题、权限和函数，并且总是以模拟模式部署。 |
| 单元测试 | 停机逻辑的每个分支都有测试，不需要连接 GCP。 |

## 重要限制

1. **它不是实时的。** 通知每天会来很多次，但通知背后的费用数据可能滞后好几个小时。一次突发用量，常常要过 3 到 6 小时才会计入预算。所以预算金额要设得**低于**你能承受的最大损失。
2. **它是破坏性的。** 解绑会停掉项目里的所有服务（结算账号模式下是账号里所有项目的所有服务），免费层服务也包括在内。Google 明确警告，资源「可能会被永久删除」。不能丢的数据请先备份。
3. **恢复要手动操作，而且可能很慢。** 重新绑定后，Google 说资源最长可能要 24 小时才能恢复，有些服务还需要手动重启。见[停机后的恢复](#停机后的恢复)。
4. **它不能替代密钥管理、配额和最小权限。** 见[多层防护](#多层防护)。

## 选择预算方案

先想清楚「花多少算太多」，再动手创建。

| 你的情况 | 方案 | 拦截什么 |
|---|---|---|
| 用真金白银付费，想给每个月设一个上限 | **A. 每月上限**：一个按月预算，**不**扣除赠金 | 本月用量超过 X，不管是赠金还是现金支付 |
| **已升级为付费账号**的结算账号里有赠金（promotional credits），不想花一分真钱 | **B. 赠金保护**：两个预算，都连到函数 | 1. 赠金快用完（留一点缓冲）；2. 一旦出现真金白银的费用 |

方案 B 为什么用两个预算：

- **赠金预算（Credit Guard）。** 用自定义周期，从今天开始、不设结束日期，所以不会重置。它扣除除赠金以外的所有抵扣类型，算出来的费用就等于「正在用赠金支付的部分」。金额设为**剩余赠金 − 缓冲**。它触发时，赠金只剩下缓冲那一点。
- **付费预算（Paid Guard）。** 按月计算，扣除全部赠金，所以统计的只有真金白银。金额设成象征性的一点，例如 1 美元。它负责兜住赠金预算漏掉的情况：赠金提前过期、某些 SKU 不在赠金范围内，或者你读错了余额。

> 还处于**免费试用**（没有升级）的结算账号不会扣真钱：试用赠金用完就会自动停用。升级之后才需要本项目。

### 保护一个项目还是整个结算账号

| `PROTECT_SCOPE` | 解绑什么 | 适用场景 |
|---|---|---|
| `project`（默认） | 只解绑 `TARGET_PROJECT_ID` | 预算只针对一个项目。 |
| `billing_account` | 结算账号下的**所有**项目，`EXCLUDED_PROJECTS` 和函数所在的项目除外 | 赠金或费用由多个项目共用，其中可能有你已经忘掉的项目。 |

之所以需要结算账号模式，是因为赠金属于结算账号，而不属于某个项目。只针对一个项目的预算，看不到其他项目也在消耗同一笔赠金；Firebase 或 AI Studio 替你创建的项目，也可能在你没注意的情况下挂到这个账号上。使用结算账号模式时：

- 创建预算时**不要**加 `--filter-projects`，让预算统计整个账号。**从已有部署切换过来？** 已经连到这个主题的所有预算，包括只针对单个项目的预算，一旦触发，都会解绑整个账号。
- 必须设置 `ALLOWED_BILLING_ACCOUNTS`。来自其他结算账号的通知一律忽略。
- **把函数部署在挂在另一个结算账号上的项目里。** 函数永远不会解绑自己所在的项目，所以这个项目的费用不受保护；而且一旦受保护的账号被停用，函数也会跟着停掉。只要函数所在的项目挂在受保护的账号上，每收到一条通知都会记一条 ERROR 日志。如果你是有意这样安排的，把函数所在的项目加进 `EXCLUDED_PROJECTS`，日志就会降为 WARNING。
- 函数会尝试解绑每一个项目。即使有的失败，其余的也照样解绑，最后再抛出错误；重试时只会处理仍然挂着的项目。如果某个项目永远无法解绑，例如[锁定了结算账号](#前提条件)的项目，每条通知都会一直重试，请把它加进 `EXCLUDED_PROJECTS`。
- 服务账号在结算账号上需要 `billing.resourceAssociations.list` **和** `billing.resourceAssociations.delete` 两项权限。Billing Account Administrator 两项都有；项目级的角色在这里不够用。

## 前提条件

- **项目不能被锁定（lock）到结算账号。** Google 的原话是：「You can't disable billing on a project that's locked to a billing account.」在控制台的 `Billing` → `Account management` 里，点项目旁边的三个点：如果 `Lock billing` 不是灰色，就说明没有锁定。

  ![billing_unlocking](/snapshots/billing_unlocking.png)

- **你需要**项目的 Owner（或同等权限），以及结算账号的 **Billing Account Administrator**，才能授予下面的权限。
- 除非特别说明，所有命令都在 **Cloud Shell** 里运行（控制台右上角的 `>_` 图标）。

  ![cloud_shell](/snapshots/cloud_shell.png)

## 部署

### 一键部署

`scripts/deploy.sh` 会一次完成下面的第 1、3、4、6 步。已经存在的资源会直接沿用，并且**总是以模拟模式部署**，所以重复运行也是安全的。创建预算（第 5 步）、测试（第 7 步）、切换到真实模式（第 8 步）和设置告警（第 9 步）仍然需要你自己做。

```bash
git clone https://github.com/wenkang-deepblue/gcp-billing-hardstop.git
cd gcp-billing-hardstop

# 项目模式
PROJECT_ID=YOUR_PROJECT_ID BILLING_ACCOUNT_ID=XXXXXX-XXXXXX-XXXXXX \
EXPECTED_BUDGET_ID=YOUR_BUDGET_ID scripts/deploy.sh

# 结算账号模式
PROJECT_ID=YOUR_HOST_PROJECT_ID BILLING_ACCOUNT_ID=XXXXXX-XXXXXX-XXXXXX \
PROTECT_SCOPE=billing_account EXCLUDED_PROJECTS="keep-this-project" \
EXPECTED_BUDGET_ID=YOUR_BUDGET_ID scripts/deploy.sh
```

加上 `DRY_RUN=1`，就只打印命令、不实际执行。其他设置项列在脚本开头。

如果函数已经存在，脚本会停下来，并显示它现有的环境变量。重新部署会替换掉**所有**环境变量，例如 `EXCLUDED_PROJECTS`，并重新打开模拟模式。请把要保留的设置全部传进去，再加上 `FORCE=1`；或者只用 `--update-env-vars` 修改单个变量（见[配置参考](#配置参考)）。

### 分步部署

每次打开 Cloud Shell 时先设置一次这些变量，下面所有命令都会用到：

```bash
PROJECT_ID=YOUR_PROJECT_ID
BILLING_ACCOUNT_ID=XXXXXX-XXXXXX-XXXXXX   # 在 Billing > Account management 里查看
REGION=us-central1
gcloud config set project "$PROJECT_ID"
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
SA="billing-killer@${PROJECT_ID}.iam.gserviceaccount.com"
```

### 第 1 步：启用 API

```bash
gcloud services enable billingbudgets.googleapis.com cloudbilling.googleapis.com \
    cloudresourcemanager.googleapis.com pubsub.googleapis.com cloudfunctions.googleapis.com \
    cloudbuild.googleapis.com run.googleapis.com eventarc.googleapis.com \
    logging.googleapis.com monitoring.googleapis.com
```

### 第 2 步：获取代码

```bash
git clone https://github.com/wenkang-deepblue/gcp-billing-hardstop.git
cd gcp-billing-hardstop
```

运行时只需要 `main.py` 和 `requirements.txt`，`.gcloudignore` 保证部署时只上传这两个文件。

### 第 3 步：创建 Pub/Sub 主题

每个要保护的项目用一个专用主题，这样别的预算就不会意外触发这个函数。

```bash
gcloud pubsub topics create billing-alerts
```

### 第 4 步：创建专用服务账号并授权

不要用默认的 Compute Engine 服务账号来运行这个函数。否则项目里所有以这个账号运行的东西，也会同时拿到结算账号的权限。

```bash
gcloud iam service-accounts create billing-killer --display-name="Billing Hardstop"

# 解绑权限。这是 Google 官方教程授予的角色。
gcloud billing accounts add-iam-policy-binding "$BILLING_ACCOUNT_ID" \
    --member="serviceAccount:$SA" --role=roles/billing.admin

# 项目的只读权限，让函数能读取项目的结算状态。
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$SA" --role=roles/browser --condition=None

# Cloud Build 用默认 compute 服务账号构建函数。
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
    --role=roles/cloudbuild.builds.builder --condition=None
```

只授予 Billing Account Administrator 就足以完成解绑，这一点已经在真实项目上验证过。Browser 角色是另有用途：读取项目的结算状态需要项目上的 `resourcemanager.projects.get` 权限。没有它，解绑照样能完成，但每条通知都会记一条 `Unable to read billing status.`，「是否已经停用」的检查会被跳过，结算账号模式下对函数所在项目的自查也无法进行。如果 `TARGET_PROJECT_ID` 是另一个项目，也要在那个项目上授予 Browser。

结算账号的角色也可以在控制台里授予：`Billing` → `Account management` → `Add principal`，填入服务账号，选择 `Billing Account Administrator`，然后点 `Save`。

![billing_management](/snapshots/billing_management.png)

Billing Account Administrator 的权限很大：它可以修改整个结算账号的预算和权限。其实解绑只需要下面**任意一项**：

- 结算账号上的 `billing.resourceAssociations.delete`；或
- 项目上的 `resourcemanager.projects.deleteBillingAssignment`（Project Billing Manager）。

Google 的权限表里，解绑这一项写的是二者任一即可，但页面的总结又要求两边都有角色。如果你想尝试更小的权限组合，请用[模拟测试](#第-7-步在模拟模式下测试)验证：日志里的 `Permission check.` 会报告这个账号实际拥有哪些权限。结算账号模式需要结算账号上的权限，另外还需要 `billing.resourceAssociations.list`。

> 只有当你的项目在 **2021 年 4 月 8 日或之前**启用过 Pub/Sub 时，才需要再运行：
> `gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-pubsub.iam.gserviceaccount.com" --role=roles/iam.serviceAccountTokenCreator`

### 第 5 步：创建预算

金额必须使用**结算账号的币种**（用 `gcloud billing accounts describe "$BILLING_ACCOUNT_ID"` 查看），而且最好用**整数**：我们遇到过 gcloud 把 `171.89` 存成 171 个单位加 89 纳单位（nanos）的情况。

**方案 A：每月上限**

```bash
gcloud billing budgets create --billing-account="$BILLING_ACCOUNT_ID" \
    --display-name="Hard-Stop-Budget" \
    --budget-amount=100USD \
    --filter-projects="projects/$PROJECT_ID" \
    --calendar-period=month \
    --credit-types-treatment=exclude-all-credits \
    --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0 \
    --notifications-rule-pubsub-topic="projects/$PROJECT_ID/topics/billing-alerts"
```

`exclude-all-credits` 表示**不**扣除赠金。所以 100 美元的预算会在用量达到 100 美元时触发，即使这些费用全由赠金支付。如果改用 `include-all-credits`，预算要等赠金全部用完、**并且**又花了 100 美元真钱之后才会触发。

**方案 B：赠金保护**（把金额和日期换成你自己的）

```bash
# 赠金预算：从今天开始累计，金额 = 剩余赠金 − 缓冲。
gcloud billing budgets create --billing-account="$BILLING_ACCOUNT_ID" \
    --display-name="Credit-Guard" \
    --budget-amount=280USD \
    --filter-projects="projects/$PROJECT_ID" \
    --start-date=2026-12-10 \
    --credit-types-treatment=include-specified-credits \
    --filter-credit-types=SUSTAINED_USAGE_DISCOUNT,COMMITTED_USAGE_DISCOUNT,COMMITTED_USAGE_DISCOUNT_DOLLAR_BASE,DISCOUNT,FREE_TIER,SUBSCRIPTION_BENEFIT \
    --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0 \
    --notifications-rule-pubsub-topic="projects/$PROJECT_ID/topics/billing-alerts"

# 付费预算：本月出现任何真金白银的费用。
gcloud billing budgets create --billing-account="$BILLING_ACCOUNT_ID" \
    --display-name="Paid-Guard" \
    --budget-amount=1USD \
    --filter-projects="projects/$PROJECT_ID" \
    --calendar-period=month \
    --credit-types-treatment=include-all-credits \
    --threshold-rule=percent=1.0 \
    --notifications-rule-pubsub-topic="projects/$PROJECT_ID/topics/billing-alerts"
```

剩余赠金在 `Billing` → `Credits` 页面查看，那里显示的是结算账号自己的币种。缓冲要够覆盖几个小时的最坏用量，因为费用数据有延迟。每次加了赠金，都要同步调高赠金预算的金额。

> **赠金是整个结算账号共用的。** 如果同一个账号下还有别的项目，限定在本项目的预算统计不到它们的用量。你可以去掉 `--filter-projects`，让赠金预算统计整个账号；但在项目模式下，函数仍然只会解绑 `TARGET_PROJECT_ID` 这一个项目。想停掉账号下的所有项目，请用[结算账号模式](#保护一个项目还是整个结算账号)。Firebase 或 AI Studio 替你自动创建的项目也可能挂在同一个账号下，很容易被忽略。

记下预算 ID，第 6 步要用：

```bash
gcloud billing budgets list --billing-account="$BILLING_ACCOUNT_ID" \
    --format="table(displayName, name.basename())"
```

预算也可以在控制台里创建（`Billing` → `Budgets & alerts` → `Create budget`）。在 `Actions` 里勾选 `Connect a Pub/Sub topic to this budget`，然后选择 `billing-alerts`。

### 第 6 步：以模拟模式部署

在 `gcp-billing-hardstop` 目录下运行。把预算 ID 填进 `EXPECTED_BUDGET_ID`，多个 ID 之间用空格分隔：

```bash
gcloud functions deploy billing-killer \
    --gen2 \
    --runtime=python313 \
    --region="$REGION" \
    --source=. \
    --entry-point=stop_billing \
    --trigger-topic=billing-alerts \
    --retry \
    --service-account="$SA" \
    --trigger-service-account="$SA" \
    --max-instances=1 \
    --timeout=300s \
    --set-env-vars="TARGET_PROJECT_ID=$PROJECT_ID,SIMULATE_DEACTIVATION=true,EXPECTED_BUDGET_ID=YOUR_BUDGET_ID"

# 允许触发器调用函数。
gcloud functions add-invoker-policy-binding billing-killer \
    --region="$REGION" --member="serviceAccount:$SA"
```

`--retry` 很重要：没有它，一次临时失败就会让这条事件丢失。

如果第一次部署报错 `Caller does not have required permission to use project`（Eventarc 触发器校验失败），说明刚启用的 API 还在生效中。等几分钟，再运行一次同样的命令即可。

如果用**结算账号模式**，把 `--set-env-vars` 那一行换成：

```bash
    --set-env-vars="^|^PROTECT_SCOPE=billing_account|ALLOWED_BILLING_ACCOUNTS=$BILLING_ACCOUNT_ID|EXCLUDED_PROJECTS=|SIMULATE_DEACTIVATION=true|EXPECTED_BUDGET_ID=YOUR_BUDGET_ID"
```

开头的 `^|^` 把分隔符换成 `|`，这样 `EXCLUDED_PROJECTS=a,b` 这样的列表就能保留逗号。

### 第 7 步：在模拟模式下测试

发布一条模拟的「超预算」通知。消息属性模仿 Cloud Billing 实际发送的内容：

```bash
gcloud pubsub topics publish billing-alerts \
    --message='{"budgetDisplayName":"Hard-Stop-Budget","costAmount":100.5,"budgetAmount":100,"budgetAmountType":"SPECIFIED_AMOUNT","costIntervalStart":"2026-12-01T00:00:00Z","currencyCode":"USD"}' \
    --attribute="budgetId=YOUR_BUDGET_ID,billingAccountId=$BILLING_ACCOUNT_ID,schemaVersion=1.0"
```

大约一分钟后查看日志：

```bash
gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="billing-killer"' \
    --freshness=10m --format="table(timestamp, severity, jsonPayload.message, jsonPayload.can_list, jsonPayload.can_unlink, jsonPayload.would_unlink.list())"
```

应该依次看到：

1. `Received budget notification.`
2. `Budget threshold reached. Starting billing shutdown flow.`
3. `Permission check.`，并且 **`can_unlink` 为 `True`**。如果是 `False`，先回到第 4 步把权限补齐，再继续。
4. `Simulation mode enabled. Billing disable skipped.`

在结算账号模式下，`Permission check.` 还会显示 `can_list`；模拟日志会列出将要解绑的项目（`would_unlink`）和保留的项目（`kept_projects`）。请仔细核对这两份清单。

![cloud_run_logs](/snapshots/cloud_run_logs.png)

强烈建议再做一次实弹演练：新建一个空的测试项目，在那里配一个 1 美元的预算和这个函数，设置 `SIMULATE_DEACTIVATION=false`，亲眼看它真的完成解绑。

### 第 8 步：切换到真实模式

> **真实模式开启后，绝对不要再发布模拟的超预算消息**，它会真的把项目解绑。切换之前，先在日志里确认所有测试消息都已处理完：失败的测试消息会被重试，而在真实模式下，这次重试会真的执行解绑。

```bash
gcloud functions deploy billing-killer --gen2 --region="$REGION" --source=. \
    --update-env-vars=SIMULATE_DEACTIVATION=false
```

从现在起，只要收到 `costAmount >= budgetAmount` 的通知，项目就会被解绑；在结算账号模式下，被解绑的是账号里除排除项和函数所在项目以外的所有项目。

### 第 9 步：设置告警

熔断了你却不知道，这个熔断器就只起了一半作用。`monitoring/` 目录里有三条告警策略：

| 策略 | 什么时候触发 |
|---|---|
| `policy-shutdown.json` | 已经停用结算（或在模拟模式下本来会停用）。 |
| `policy-errors.json` | 函数记录了错误，例如权限不足，或运行函数的项目本身结算被停了。 |
| `policy-heartbeat.json` | **连续 6 小时没有收到任何预算通知。** 即使没有用量，预算每天也会发好几次通知；一直收不到，就说明链路断了：预算和主题的连接被删除、触发器被删除，或者运行函数的项目被停用。 |

```bash
# 1. 邮件通知渠道（也可以在 Monitoring > Alerting > Edit notification channels 里创建）。
gcloud alpha monitoring channels create --display-name="Billing Hardstop" \
    --type=email --channel-labels=email_address=YOU@EXAMPLE.COM
CHANNEL=$(gcloud alpha monitoring channels list \
    --filter='displayName="Billing Hardstop"' --format='value(name)')

# 2. 统计收到通知次数的日志指标（心跳告警要用到）。
gcloud logging metrics create billing_hardstop_notifications \
    --description="Budget notifications received by billing-killer" \
    --log-filter='resource.type="cloud_run_revision" AND resource.labels.service_name="billing-killer" AND jsonPayload.message="Received budget notification."'

# 3. 创建三条告警策略。
for f in monitoring/policy-*.json; do
  gcloud monitoring policies create --policy-from-file="$f" --notification-channels="$CHANNEL"
done
```

如果你给函数改了名，要先把过滤条件里的 `billing-killer` 换掉。如果创建心跳策略时提示找不到指标，是新指标还没生效，等一分钟再重新运行上面的循环即可。心跳告警要等收到第一条通知后才开始生效，而新建预算后，第一条通知可能要等好几个小时。

### 第 10 步：检查清单

- [ ] 日志 `Permission check.` 显示 `can_unlink` 为 `True`。
- [ ] `SIMULATE_DEACTIVATION=false`（用 `gcloud functions describe billing-killer --gen2 --region="$REGION"` 查看）。
- [ ] `EXPECTED_BUDGET_ID` 里正好是连到 `billing-alerts` 的那几个预算。
- [ ] 预算金额用的是结算账号的币种，并为几个小时的数据延迟留出了余量。
- [ ] 三条告警策略都已创建，邮件渠道也已验证。
- [ ] 项目没有被锁定到结算账号。
- [ ] 已在测试项目上做过实弹演练，或者你明确接受不做演练的风险。

## 停机后的恢复

> **先重新设置预算，再重新绑定。** 预算此时仍然处于超额状态。如果先重新绑定，下一条通知（通常一小时以内）就会再次把项目解绑。

1. **找到原因。** 在 `Billing` → `Reports` 里按项目和 SKU 分组查看，然后处理掉：吊销密钥、停掉 Agent、删除失控的资源。
2. **重新设置预算。** 让它的金额高于已经统计到的费用：
   - 按月预算：调高金额，或者等到下个月 1 日自动重置。
   - 赠金预算：新金额 = 预算上显示的当前费用 + 从现在起你愿意再用的额度。只改金额不会改变预算 ID，所以 `EXPECTED_BUDGET_ID` 不用动。

   ```bash
   gcloud billing budgets update BUDGET_ID --billing-account="$BILLING_ACCOUNT_ID" --budget-amount=NEW_AMOUNT
   ```

3. **重新绑定之前，先切到模拟模式：** `--update-env-vars=SIMULATE_DEACTIVATION=true`。Pub/Sub 可能还在重新投递某条旧的超预算消息（例如之前处理失败的那条）。在模拟模式下，这条消息会被无害地处理掉；在真实模式下，它会再次把项目解绑。等日志里出现一条新的 `Current cost is still below budget.` 之后，再切回 `false`。
4. **重新绑定：**

   ```bash
   gcloud billing projects link "$PROJECT_ID" --billing-account="$BILLING_ACCOUNT_ID"
   ```

   在结算账号模式下，重新绑定你还需要的项目。每个被解绑的项目都有一条自己的 `Billing disabled successfully.` 日志，请以这些日志为准，而不要只看 `Billing account shutdown finished.` 里的 `unlinked` 列表：遇到部分失败、重试或超时的情况，被解绑的项目会分散在多次投递里，那条汇总日志也可能没有。

   ```bash
   gcloud logging read 'resource.labels.service_name="billing-killer" AND jsonPayload.message="Billing disabled successfully."' \
       --freshness=7d --format="table(timestamp, jsonPayload.project_name)"
   ```

5. **重启服务。** 有些资源最长可能要 24 小时才能恢复，有些需要手动重启。结算停用期间被 Google 删除的资源无法恢复。

## 配置参考

| 变量 | 默认值 | 含义 |
|---|---|---|
| `PROTECT_SCOPE` | `project` | `project`：解绑一个项目；`billing_account`：解绑结算账号下的所有项目。其他值会记一条错误日志，不解绑任何项目。 |
| `TARGET_PROJECT_ID` | 函数所在的项目 | 项目模式下要解绑的项目。依次回退到 `GCP_PROJECT`、`GOOGLE_CLOUD_PROJECT`、metadata 服务器。 |
| `ALLOWED_BILLING_ACCOUNTS` | （空） | 结算账号 ID，用空格或逗号分隔。其他账号的通知会被忽略。结算账号模式下**必须设置**，项目模式下可选。 |
| `EXCLUDED_PROJECTS` | （空） | 结算账号模式下要保留的项目 ID，用空格或逗号分隔。函数所在的项目总是保留。 |
| `SIMULATE_DEACTIVATION` | `true` | `true`：只记日志、检查权限；`false`：真的解绑。 |
| `EXPECTED_BUDGET_ID` | （空：接受任何预算） | 一个或多个预算 ID，用空格或逗号分隔。其他预算的通知会被忽略。**推荐设置。** |
| `EXPECTED_BUDGET_NAME` | （空） | 预算显示名称，必须完全一致。为兼容旧版保留，建议改用 `EXPECTED_BUDGET_ID`。 |

在代码目录下管理环境变量：

```bash
gcloud functions describe billing-killer --gen2 --region="$REGION" \
    --format="yaml(serviceConfig.environmentVariables)"                     # 查看
gcloud functions deploy billing-killer --gen2 --region="$REGION" --source=. \
    --update-env-vars=SIMULATE_DEACTIVATION=true                              # 修改一个
gcloud functions deploy billing-killer --gen2 --region="$REGION" --source=. \
    --remove-env-vars=EXPECTED_BUDGET_NAME                                    # 删除一个
```

## 常见问题与坑

**为什么用量突增几个小时后才停机？** 因为费用数据有延迟。一个真实的例子：一批在 UTC 12:35–12:48 运行的大模型调用，到 UTC 18:31 才计入预算。缓冲要按这个量级来留。

**提醒邮件说已经到 100%，可控制台显示赠金还剩 64%。** 邮件里的百分比是相对**预算金额**的，不是相对赠金总额。在方案 B 里，赠金预算到 100% 的意思是「只剩下缓冲那部分了」。

**能用别的币种创建预算吗？** 不能。预算只能使用结算账号的币种，用其他币种创建会返回 `INVALID_ARGUMENT`。`Credits` 页面显示的也是账号自己的币种，那里的「$」可能是港币，也可能是新加坡元。

**重新绑定后，一小时内又被解绑了。** 因为预算仍然超额。见[停机后的恢复](#停机后的恢复)。

**我把函数部署在另一个项目里，要注意什么？** 那个项目的结算必须一直正常。如果它的结算被停用了（例如挂在一个赠金会用完的免费试用账号上），函数就跑不起来，所有保护都会失效。错误告警和心跳告警能发现这种情况。

**结算账号模式解绑了一个我不知道的项目。** Firebase、AI Studio 等工具会替你创建项目，这些项目可能挂在你的结算账号上。先跑一次模拟，看清 `would_unlink` 里有哪些项目；必须保留的，加进 `EXCLUDED_PROJECTS`。模拟日志还会列出 `unmatched_excluded`：没有匹配到任何已挂载项目的排除项，通常是拼写错误。真实模式也会记录这个字段；如果因此一个项目都没解绑，还会记一条 WARNING。

**同一条通知会被处理两次吗？** 会，因为通知是「至少送达一次」。但函数每次都会先查结算状态，所以重复处理没有副作用。

**Gemini API 返回 429「spend rate」错误，可我离预算还远。** 这是 Gemini API 自己按层级（tier）设定的速率和支出限制，和本项目无关。见 [Gemini API 速率限制](https://ai.google.dev/gemini-api/docs/rate-limits)。

## 多层防护

这个熔断器是最后一道防线，不是唯一一道。请配合以下措施一起使用：

1. **原生支出上限（spend cap）**，2026 年 10 月 31 日起正式可用。类型为 *Spend cap enforcement* 的预算，会在**一个项目里的一个服务**本月费用达到上限后，暂停这个服务的新用量。支持的服务有：Gemini API、Gemini Enterprise Agent Platform（原 Vertex AI）、Cloud Run、Cloud Run functions。需要注意：
   - 它按**扣除赠金前**的原价计算；
   - 每月重置；
   - 不覆盖 Compute Engine 和 Cloud SQL；
   - 对 AI 服务可以在几分钟内生效，比本熔断器快得多；
   - **不要在运行 `billing-killer` 的项目里给 Cloud Run functions 设支出上限**，否则这个上限可能把熔断器本身也暂停掉。

   详见 [Google 官方文档](https://docs.cloud.google.com/billing/docs/how-to/budgets-spend-caps)。
2. **配额。** 在 `IAM & Admin` → `Quotas` 里，调低大模型 API 的请求数和 token 配额，以及实验项目的 vCPU 和 GPU 配额。
3. **API 密钥限制。** 把每个密钥限定在特定的 API，以及特定的 IP、引用来源（referrer）或应用包名。
4. **最小权限。** 不要为了省事，就给服务账号 Owner 或 Editor 角色。
5. **环境隔离。** 把实验和自主 Agent 放在单独的项目里，每个项目配一个低预算和自己的熔断器。
6. **费用异常检测。** 在 `Billing` → `Anomalies` 里开启异常告警。

## 开发

本项目不使用云端 CI，所有检查都在本地运行。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
scripts/check.sh
```

`scripts/check.sh` 会依次运行 ruff、单元测试和 `scripts/check_private_ids.py`；后者发现真实的结算账号 ID 或项目编号就会报错。扫描脚本还会读取一个可选的、被 git 忽略的 `.private-denylist` 文件：把你自己的项目 ID 和邮箱地址写进去，每行一个。如果想在每次提交前自动运行全部检查：

```bash
ln -sf ../../scripts/check.sh .git/hooks/pre-commit
```

版本变更见 [CHANGELOG.md](CHANGELOG.md)。

## 许可证

[GPL-3.0](LICENSE.md)
