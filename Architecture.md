# Toolplan architecture

**Working v3 baseline · V4 SDK preview · Phase 6 offline validation complete**

[Source baseline 9007920](https://github.com/ChahatUpadhyay/toolplan/tree/9007920c0c7320638e9542e2dfecb8a904a1aea9) · [Release plan](FINAL_RELEASE_PLAN.md) · [Integration guide](docs/INTEGRATION.md) · [Evidence guide](docs/EVIDENCE.md)

Toolplan lets a model or application describe a task once. A host compiles that description into checked operations, runs them through registered tools and returns the requested result. **The model-facing contract controls token use. The execution strategy controls requests, bytes and latency.** Either can change while the other stays fixed.

[System diagram](#1-system-architecture) · [Code map](#code-map) · [ER diagrams](#entity-relationships) · [SDK flow](#sdk-call-flow) · [Worked examples](#3-two-worked-examples) · [Token evidence](#4-token-evidence) · [Model interface](#5-model-interface) · [Recovery](#6-state-and-recovery) · [Verification](#7-verification-and-release-criteria)

## 1. System architecture

**Phase 1 entry points.** The [SDK and CLI](docs/SDK.md) accept versioned plans and unversioned v3 documents. A host can already scope a catalog explicitly, make one checked literal call or return only a plan's selected value. The [Phase 4 SDK](docs/SDK.md#task-sessions) lets the host choose a relevant subset, expand compact IDs and page results with an optional persistent model adapter.

The model is optional. A Python application can submit a plan without invoking an LLM.

```mermaid
flowchart TB
    app["Python or CLI"] --> entry
    model["Optional model"] --> facade["Scoped task session"]
    facade --> entry
    subgraph host["Trusted application host"]
        entry{"Request type"}
        entry -->|Plan| compiler["Compile dependency stages"]
        compiler --> opt["Group reads and select routes"]
        entry -->|Direct call| literal["Check literal arguments"]
        literal --> guard["Check permissions and limits"]
        opt --> guard
        guard --> native["Native Python binding"]
        guard --> adapter["MCP client binding"]
    end
    native --> data["Database, API or local code"]
    adapter --> server["MCP server"] --> data
    data -->|Binding returns data| result["Host checks and shapes results"]
    result --> caller["SDK value or plan result"]
    result --> view["Bounded page for task session"]
    classDef primary fill:#143856,stroke:#143856,color:#ffffff
    classDef provider fill:#dcf6ed,stroke:#19816c,color:#164438
    class compiler,opt,guard primary
    class data,server provider
    style host fill:#edf5fc,stroke:#5686ac,color:#143856
```

The **host** chooses the principal, accessible resources, callable names, schemas and interchangeable routes. A plan may contain data and references. It cannot register a function, select an arbitrary server or execute a Python or SQL string on its own. Registered provider code remains trusted and runs without a Toolplan sandbox.

### Code map

Start with [`examples/reuse.json`](examples/reuse.json) and follow one invocation down the table. The installable library is under [`toolplan/`](toolplan). The benchmark drivers and their captured evidence live separately.

| Where to look | Entry points | What happens there |
|---|---|---|
| [CLI entry](toolplan/__main__.py) and [commands](toolplan/cli.py) | `main`, `dispatch`, `_remote` | Parse the command, select the host registry and choose local or MCP execution. |
| [Python SDK](toolplan/sdk.py) | `Toolplan.register`, `bind`, `register_mcp`, `compile`, `run`, `call` | Install bindings atomically, check the plan version, expose direct calls or prepared plans and translate failures. |
| [Bindings](toolplan/bindings.py) and [MCP bridge](toolplan/bridge.py) | `Binding`, `native_bindings`, `mcp_bindings`, `connect`, `connect_http` | Attach a validated callable to a name. The host owns the connection, credentials and allowlist. Reads require an explicit declaration. |
| [Plan schema](toolplan/schemas/plan.json) and [compiler](toolplan/runtime.py) | `Plan`, `Step`, `Output`, `Runtime.compile`, `Program` | Validate static inputs and references. Order dependencies and write barriers into stages. Cache compiled call sites. |
| [Optimized executor](toolplan/optimizer.py) | `Optimizer.compile`, `OptimizedProgram._execute`, `_dispatch_group`, `_invoke` | Expand stages, group by binding, reuse eligible reads, dispatch chunks and restore positions. |
| [Routing](toolplan/routing.py) and [profiles](toolplan/profiles.py) | `RouteSelector.select`, `FrozenProfiles` | Choose among eligible routes. Fixed routing is the SDK default. Frozen calibration data is optional. |
| [Guards](toolplan/guards.py) and [retry handling](toolplan/resilience.py) | `Authorization`, `Limits`, `Run.expand`, `Run.reserve`, `Report` | Check scope and budgets before dispatch, account for attempts, and preserve ambiguous write outcomes. |
| [Provider example](toolplan/source.py) and [local fixtures](toolplan/fixtures.py) | `record_service`, `inventory_get` | Execute the actual operation. A native callable can still perform network or database I/O. |
| [Task session](toolplan/session.py), [compact syntax](toolplan/compact.py), [paging](toolplan/pages.py) and [model client](toolplan/model.py) | `ToolSession.run`, `ask`, `Vocabulary.expand`, `PageStore`, `ModelClient` | Resolve task-local tool IDs, bound the visible response and manage conversation state separately from tool connections. |
| [Replay](toolplan/tokens.py), [study](scale/phase6.py) and [scorer](scripts/phase6_score.py) | `replay`, `run`, `score` | Measure transcripts and execution separately. [Tests](tests) check behavior and [saved evidence](evidence/phase6) supports offline verification. |

### Entity relationships

These ER diagrams describe the in-memory objects and their lifetimes. Toolplan requires no central database. Each line reads both ways. A double bar means exactly one, a circle allows zero, and a fork means many. Only fields useful for tracing one request are shown.

**Plan and registry.** A valid plan contains 1–64 steps and one output. A step ID is unique inside its plan. Each tool name resolves in the host's registry. A reference such as `$first.sku` makes one step depend on another. The compiler also adds dependencies around writes and rejects cycles.

```mermaid
erDiagram
    PLAN ||--|{ STEP : contains
    PLAN ||--|| OUTPUT : specifies
    STEP ||--o| OUTPUT : supplies
    STEP }o..o{ STEP : depends_on
    STEP }o..|| BINDING : resolves_to
    BINDING ||--o| READ_POLICY : uses
    PLAN {
        string version
        int concurrency
    }
    STEP {
        string id
        string tool
        object args
        expression each
    }
    OUTPUT {
        string source
        predicate where
        string select
    }
    BINDING {
        string name
        bool read_only
        int bulk_limit
    }
    READ_POLICY {
        string scope
        bool reuse
        int limit
    }
```

`Output.source` must name a step in the same plan. `Step.tool` names the primary binding. The policy relationship describes one registration in that registry. A read can have a policy that disables reuse while retaining batching or projection. Writes cannot have a read policy.

**Execution and accounting.** The same prepared plan can be run many times. Each invocation gets fresh state, counters and a read memo. A successful SDK execution yields one `Result`. An aborted execution can instead attach a `Report` to a `ToolplanError`. A compilation error can occur before a run exists.

```mermaid
erDiagram
    PREPARED_PLAN ||--o{ RUN : starts
    RUN ||--o| RESULT : succeeds_with
    RUN ||--o| REPORT : records
    RESULT ||--o{ DECISION : includes
    RESULT {
        object value
        map operations
    }
    DECISION {
        string tool
        string route
        int logical
        int dispatched
        int calls
        int attempts
    }
    REPORT {
        list outcomes
        list writes
        int attempts
        int returned_bytes
    }
```

The diagram covers prepared SDK execution. Direct calls bypass the plan. A decision describes **one nonempty group of calls to one binding in one stage**. Many steps can share that group. One mapped step may expand to zero or many positions. A memo hit can complete a group with zero provider calls. A retry can increase the number of attempts without adding a logical operation.

### Where MCP fits

| Path | Where the workflow runs | What crosses MCP |
|---|---|---|
| Native | Host calls registered Python functions. They can still make HTTP or SQL requests. | No MCP exchange |
| Per-tool MCP | Host compiles and invokes remote primitives through the adapter. | One tool request per dispatched primitive, unless a bulk tool is bound |
| Whole-plan MCP | A server explicitly exposes [`execute_plan`](toolplan/demo.py) and runs the plan with its own bindings. | One plan request, potentially many downstream calls |
| Dedicated MCP query | A server implements a domain operation such as the [taxi query](scale/harness.py). | One task-specific request with a compact schema |

The CLI's `native` demo uses the SDK without a reuse policy. The [`v3` demo](toolplan/v3.py) enables scoped reads using the current fixed selector. The Phase 6 benchmark loads the historical selector from [the archived v3 revision](https://github.com/ChahatUpadhyay/toolplan/tree/9007920c0c7320638e9542e2dfecb8a904a1aea9) separately. The demo MCP modes use the base runtime on the host or server, over stdio or HTTP. A server needs an explicit plan tool to accept whole plans.

## 2. Execution flow

### SDK call flow

Choose `app.call` for a single known operation, `app.run` for a workflow or `session.run` for a compact task request. The host can also compile once and invoke `prepared.run()` repeatedly. The compiler builds Python call sites and a dependency schedule. It emits no machine code.

```mermaid
flowchart TD
    direct["Toolplan.call"] --> validate["Validate literal arguments"]
    validate --> invoke["Run checks and Binding.call"]
    invoke --> raw["Return checked value"]
    full["Toolplan.run"] --> sdk["Toolplan.compile"]
    compact["ToolSession.run"] --> expand["Vocabulary.expand"]
    expand --> sdk
    sdk --> compiler["Optimizer.compile"]
    compiler --> cache{"Runtime.compile cache hit?"}
    cache -->|No| stages["Validate and build stages"]
    cache -->|Yes| wrap["Wrap Program in OptimizedProgram"]
    stages --> wrap
    wrap --> prepared["PreparedPlan._execute"]
    prepared --> exec["OptimizedProgram.run"]
    exec --> finish["Dispatch stages and build Result"]
    finish -->|SDK| caller["Result with host report"]
    finish -->|Session| page["Page with report kept locally"]
    classDef main fill:#143856,stroke:#143856,color:#ffffff
    classDef done fill:#dcf6ed,stroke:#19816c,color:#164438
    class sdk,prepared,exec main
    class raw,caller,page done
```

An invalid plan stops before dispatch. Access or budget checks can also stop a later stage. The optimized executor uses the base `Program` for its stages, limits and output expression. It runs its own scheduler. The separate `Program.run` method is the base execution path used by the demo MCP runtime.

### Dispatch within a stage

Independent read groups can overlap within the configured concurrency limit. A write occupies a stage by itself.

```mermaid
flowchart TD
    start["Compile plan"] --> resolve["Resolve stage inputs and check budget"]
    resolve -->|Invalid| stop["Stop with error"]
    resolve -->|Valid| group{"Group type?"}
    group -->|Write| effect["Clear memo and write once"]
    group -->|No read policy| scalar["Scalar calls"]
    group -->|Reuse enabled| reuse["Deduplicate and check memo"]
    group -->|Policy disables reuse| dispatch
    reuse -->|Missing values| dispatch["Choose scalar, batch or pushdown"]
    reuse -->|All found| restore["Restore read positions"]
    dispatch --> restore
    scalar --> restore
    restore --> save["Store stage results"]
    effect --> save
    save -->|Next stage| resolve
    save -->|Last stage| finish["Return selected result"]
    classDef primary fill:#143856,stroke:#143856,color:#ffffff
    classDef readPath fill:#dcf6ed,stroke:#19816c,color:#164438
    classDef warning fill:#ffefde,stroke:#be6a20,color:#713608
    class resolve,save,finish primary
    class reuse,dispatch,restore,scalar readPath
    class effect,stop warning
```

Any validation or dispatch error stops normal progression. In particular, failure of a bulk operation does not trigger an automatic replay of every item.

1. **Compile.** The default limits are 64 KiB of canonical plan JSON, 64 steps, 256 logical calls and concurrency from 1 to 32. The runtime caches up to 32 compiled programs per instance. Keep instances separate by principal. Cached programs contain call sites and plan constants.
2. **Resolve.** A reference such as `$cart.cart_id` creates a dependency. A mapped read uses `each` and `$item`. Charge every logical position against the budget before removing duplicates. A later dynamic error can occur after an earlier write.
3. **Decide whether reuse is safe.** The host opts in through `ReadPolicy`. The key combines the binding name, scope and canonical resolved arguments. The scope must identify an interchangeable snapshot and permission context. A label alone cannot enforce access. The memo lasts one run and clears at each write.
4. **Build eligible routes.** A read policy can restrict routes. Bulk reads need a registered binding and at least two missing inputs. A one-item batch tail requires permission for the scalar binding. For pushdown, the final mapped output must select a field, the group must belong to that step, all positions must come from newly requested values and the provider must support the exact expression. If pushdown is ineligible the host can filter and project locally through another allowed route.
5. **Select and execute.** Fixed selection minimizes calls. At equal counts it favors scalar for one missing row and pushdown, then batch, then scalar for larger groups. A semaphore bounds concurrent dispatch. Each bulk response must account for every input. Pushdown returns a pair per input indicating whether it matched and the projected value. Rejected positions use `(False, None)`.
6. **Reconstruct.** Map results back to logical positions before returning the selected values. Preserve order, repeated positions and valid nulls. A group decision distinguishes logical calls, distinct missing inputs and dispatched chunks. Count retries, wire requests and database statements separately.

### Phase 2 execution checks

The [host grant and limits](toolplan/guards.py) are attached to the compiled program. Each invocation creates fresh counters and an outcome for each source step. Static inspection checks tool membership without running permission callbacks. Direct calls skip planning and use the same dispatch checks. The [SDK example](docs/SDK.md#bounded-execution) shows how a live permission change invalidates a prepared operation.

```mermaid
flowchart TD
    host["Host registry, grant and limits"] --> resolve["Validate inputs and resolve references"]
    resolve --> permit{"Current grant permits all rows?"}
    permit -->|No| stop["Stop the stage and skip dependent work"]
    permit -->|Yes| reuse{"Approved run-local read available?"}
    reuse -->|Yes| state["Accept checked values into state"]
    reuse -->|No| wait["Choose one eligible route and wait for capacity"]
    wait --> guard{"Time, attempts and live access remain?"}
    guard -->|No| stop
    guard -->|Yes| send["Reserve one attempt and dispatch"]
    send -->|Reply| verify{"Size, schema and correlation valid?"}
    verify -->|Yes| state
    verify -->|No| stop
    send -->|Timeout| retry{"Retry policy permits another attempt?"}
    retry -->|Yes| backoff["Back off and recheck authorization"]
    backoff --> guard
    retry -->|No| stop
    state -->|Later stage| resolve
    state -->|Last stage| output["Check final bytes and return selected value"]
    output --> report["Keep ordinal report on host"]
    stop --> report
```

An attempt counts one provider invocation, including each retry. Memo hits consume logical positions without another invocation. The host enforces maximum concurrency across tool groups within a run. Sync providers execute on workers. Async providers must yield control. A stopped run may leave a remote effect in progress. The report records that uncertainty. A failed or unvalidated group cannot release a dependent write.

### Phase 3 routing

The [serving selector](toolplan/routing.py) chooses one eligible route for a group of equivalent reads. Its default uses request count and a stable priority order. A host can opt into a [frozen bundle](toolplan/profiles.py) after calibrating in a separate read-only application. The normal model interface remains unchanged. The SDK and CLI perform no exploratory requests.

```mermaid
flowchart TD
    train["Offline read-only fixture"] --> force["Host forces eligible routes on separate runs"]
    force --> verify["Verify answers against oracle"]
    verify --> freeze["Freeze latency, attempts and response bytes with expiry"]
    freeze --> bundle["Trusted host artifact"]
    serving["Resolved and authorized group"] --> write{"Write barrier?"}
    write -->|Yes| ordered["Run ordered write under Phase 2 policy"]
    write -->|No| filter["Filter semantic, permission and request constraints"]
    filter --> match{"Valid profile for this scope and shape?"}
    bundle --> match
    match -->|Yes| budget["Exclude estimates outside remaining limits"]
    budget --> ranked["Rank measured candidates by cost"]
    match -->|No| fixed["Fewest calls, then stable priority"]
    ranked --> choose["Honor an eligible host override or choose one route"]
    fixed --> choose
    choose --> check["Recheck live access and budgets at dispatch"]
    check --> measure["Validate response and record actual group costs"]
    measure --> drift{"Drift or provider failure?"}
    drift -->|Yes| disable["Disable affected key for later requests"]
    drift -->|No| retain["Keep frozen measurements unchanged"]
```

An empty eligible set fails closed. Neither ranking nor drift causes a second dispatch to a competing route. The host can retry a transient read under its existing budget. A calibrated profile key covers the provider and permissions revisions, principal, resource, snapshot, allowed tools, plan shape, resolved counts, route capacities and effective concurrency. The key omits literal values, so a new data distribution can still change cost. The host must update its revisions and recalibrate when semantics change.

The [SDK example](docs/SDK.md#offline-calibration-and-serving) shows the ranking weights, redacted traces, host override and drift policy. The [regression report](docs/PHASE_3.md) explains why learned routing remains opt-in.

## 3. Two worked examples

### Inventory with repeated reads

Run the [existing plan](examples/reuse.json) from a configured checkout with `python -m toolplan run examples/reuse.json --mode v3`. The [demo binding](toolplan/fixtures.py) returns units and warehouse notes. The caller wants only SKUs with fewer than five units.

| Stage | Requested work | Actual work |
|---|---|---|
| 1 | `first` reads SKU 5. Independent map `stock` reads `[5, 9, 9, 18, 5, 21]`. | Seven logical reads resolve to four scalar calls for 5, 9, 18 and 21. |
| 2 | `same` reads `$first.sku`, which resolves to 5. | One logical read reuses the earlier result. No new call. |
| Output | Filter the `stock` positions by units and select SKU. | Return `[5, 9, 9, 18, 5]`. SKU 21 is excluded. The model need never see the notes. |

This example saves four dispatches through reuse alone. The fixture binds neither a bulk operation nor SQL pushdown. A caller that sends the same final value to the model before and after reuse will see identical result token counts.

To trace the same input through the Python SDK, run this from the repository root. It requires only the core dependencies. The assertions check the stages, the returned values and the physical attempts.

```python
import asyncio
import json
from pathlib import Path

from toolplan import ReadPolicy, Toolplan
from toolplan.fixtures import inventory_get

doc = json.loads(Path("examples/reuse.json").read_bytes())
app = Toolplan().register(
    inventory_get, read_only=True, policy=ReadPolicy("inventory-demo")
)
stages = app.explain(doc)["stages"]
assert [[op["id"] for op in group] for group in stages] == [["first", "stock"], ["same"]]

prepared = app.compile(doc)
result = asyncio.run(prepared.run())
assert result.value == [5, 9, 9, 18, 5]
assert result.operations == {"inventory_get": 8}
assert [(d.route, d.logical, d.calls) for d in result.decisions] == [
    ("scalar", 7, 4), ("reuse", 1, 0)
]
assert result.report.attempts == 4
print(result.value)
```

Change the policy to `ReadPolicy("inventory-demo", reuse=False)` to compare behavior. The output and eight logical operations stay the same. Both groups now dispatch scalar calls, seven followed by one. Adjust the last two assertions accordingly.

### Counting trips at the data source

The [small proof](scale/proof.py) uses 2,000 synthetic rows. Its [plan builder](scale/harness.py) produces this plan for qualifying fares of at least 2,500 cents.

```json
{
  "steps": [
    {
      "id": "stats",
      "tool": "read_stats",
      "each": [9, 1, 9, 2, 3, 4, 5, 6, 7, 8, 1, 6],
      "args": {"part": "$item", "metric": "fare", "threshold": 2500}
    }
  ],
  "output": {"source": "stats", "select": "hits"},
  "concurrency": 8
}
```

Twelve positions become nine distinct ranges. The provider accepts eight ranges per statement. It computes just the requested count for eight ranges and then one more. The executor restores all twelve positions. The fixture deliberately makes each count equal its partition number so a reader can check the answer by eye.

| Route in `python -m scale.proof` | MCP tool calls | SQL statements | Ranges scanned |
|---|---:|---:|---:|
| Per-part MCP | 12 | 12 | 12 |
| Tuned v2, batched summaries | 0 | 2 | 9 |
| V3, automatic pushdown | 0 | 2 | 9 |
| V2, specialized SQL | 0 | 2 | 9 |
| Dedicated MCP query | 1 | 2 | 9 |

The same SQL statement count can hide different aggregation work. The same model request can also trigger different SQL. These are separate measurements.

## 4. Token evidence

### Live CLI usage

**V3 used 1,497 fewer total tokens across three correct answers than per-part MCP.** These totals sum the two turns for each question in the [fare](scale/results/live-fare.json), [distance](scale/results/live-distance.json) and [card payment](scale/results/live-card.json) receipts.

| Observed metric | Per-part MCP | V3 | V3 difference |
|---|---:|---:|---:|
| Correct answers | 3/3 | 3/3 | Same |
| Input, including cached | 81,763 | 80,901 | 862 fewer |
| Cached input, included above | 53,760 | 53,760 | Same total |
| Uncached input | 28,003 | 27,141 | **3.08% fewer** |
| Generated output | 961 | 326 | 66.08% fewer |
| Total input plus output | 82,724 | 81,227 | **1.81% fewer** |

The diagram shows the sum across the three workflows. Each arrow gives per-part MCP first and v3 second. The first model response describes operations. The host executes them. The second response answers the question.

```mermaid
sequenceDiagram
    participant H as Host
    participant M as Model
    participant P as Tools and data
    H->>M: Planning input · 39,758 vs 40,506
    M-->>H: Proposed operations · 916 vs 281
    H->>H: Validate requested reads
    H->>P: Dispatch approved work
    P-->>H: Return aggregates
    H->>M: Answer input · 42,005 vs 40,395
    M-->>H: Final answers · 45 vs 45
```

V3 spent **748 extra tokens** on initial inputs. It saved **635** on generated operations and **1,610** on second-turn inputs. Final answer lengths were identical. The [live harness](scale/live.py) sent the relevant catalog and proposed action again on the second turn. This makes compact actions useful twice.

The pilot requested `gpt-6.2-sol` at low reasoning effort. It used fresh CLI calls, host-checked arguments and one scored attempt per question and route. The exact backend revision was unavailable. The per-part baseline already exposed only `read_stats`. Cache use varied by task. For the distance question, v3 consumed **16,320 uncached input tokens** against **5,717** for MCP, despite matching aggregate cached totals across the three tasks.

[Tuned v2](scale/results/REPORT.md#live-totals) used 81,641 total tokens for three correct answers, just 414 more than v3. Dedicated MCP used 79,277 but completed only two of three questions correctly. The [earlier inventory pilot](results/LIVE.md) recorded 23,641 tokens for MCP and 23,020 for a native plan, a 2.63% reduction in a single pre-v3 comparison. These observations do not establish general savings or billing reductions.

### Transcript replay

[Replay](toolplan/tokens.py) counts the serialized inputs and generated messages using `o200k_base`. It excludes provider-specific framing, hidden reasoning and cache adjustments. The [100M benchmark](scale/results/bench-100m.json) reports these mean tokens per workflow, rounded to whole tokens.

| Request | Per-part MCP | Tuned v2 | V3 | Dedicated MCP | V3 vs per-part |
|---|---:|---:|---:|---:|---:|
| 1 partition | 450 | 886 | 886 | 431 | **96.89% more** |
| 20 unique partitions | 2,177 | 1,226 | 1,226 | 771 | **43.68% fewer** |
| 40 reads of 20 partitions | 3,904 | 1,571 | 1,571 | 1,116 | **59.76% fewer** |

The dedicated query has the smallest transcript in every row. V2 and v3 expose the same model-visible plan and result, so their replay counts match exactly. On [240 held-out MovieLens windows](results/EVENTS.md), per-record MCP used 308,335 replay tokens versus 243,341 for v3, a 21.08% reduction. A dedicated MCP query used 136,301.

**Peak context is a separate constraint.** In the [checkout replay](results/measurements.json), a plan cut five model turns to two and total tokens from 3,230 to 1,720. Yet the largest single input grew from 731 to 876 tokens. All three compiled paths, including client-side MCP, whole-plan MCP and native execution, used 1,720 tokens. Cutting transport hops alone left that number unchanged.

## 5. Model interface

**Phase 4 SDK.** The host selects the smallest sufficient interface before generation. A [task session](toolplan/session.py) binds one principal, revision and registry. Its [vocabulary](toolplan/compact.py) maps sorted tool indices and short references to a version 1 document. The same compiler and validation rules still apply. A direct call can skip the plan. Rewriting a plan after generation cannot recover tokens already spent.

```mermaid
flowchart TD
    scope["Select permitted tools for this task"] -->|Single operation| direct["Direct or dedicated tool"]
    scope -->|Workflow| small["Compact plan"]
    direct --> run["Authorize, validate and execute"]
    small --> run
    run --> shape["Project fields and check coverage"]
    shape -->|Complete| answer["Answer with evidence"]
    shape -->|Partial| page["Summary and scoped handle"]
    page -->|Enough detail| partial["Answer with explicit limits"]
    page -->|Need more| valid["Check scope, expiry and budget"]
    valid -->|Allowed| fetch["Read one page"]
    fetch --> shape
    valid -->|Denied| blocked["Report incomplete coverage"]
    classDef primary fill:#143856,stroke:#143856,color:#ffffff
    classDef done fill:#dcf6ed,stroke:#19816c,color:#164438
    classDef warning fill:#ffefde,stroke:#be6a20,color:#713608
    class scope,run,shape primary
    class answer,partial done
    class blocked warning
```

| Mechanism | SDK contract | Failure behavior |
|---|---|---|
| Scoped catalog | Restrict by permissions first. Choose relevant tools from that set. Expand an ID against a pinned catalog version and validate using the full binding schema. | Reject unknown IDs or changed meanings. Refresh the permitted catalog when needed. |
| Direct call | For one lookup or a known dedicated query, omit generic plan instructions. Apply the same input, authorization and budget checks. | Ask for missing inputs or expose the relevant plan syntax if multiple steps are needed. |
| Compact plan | Keep references between steps inside the executor. Suppress intermediate rows and internal traces from prompts. | Surface errors with the failed step and safe diagnostic fields. Avoid returning raw payloads. |
| Bounded result | Select needed fields and return a source alias, coverage, truncation and an optional next-page handle. | A truncated search cannot support an exhaustive claim. State what remains unchecked. |
| Persistent session | Reuse instructions within an authorized session. Keep the conversation lifetime independent from MCP connections and pooled database clients. | Reset on principal or permission changes. Fall back to a fresh session when history grows too large. Count that cost. |

The [page store](toolplan/pages.py) retains a detached result and the arguments required to recheck access. Handles are single-use with a fixed expiry. The store checks the original grant on every continuation. A changed host revision invalidates the whole task. A page never reissues the operation. See the [SDK reference](docs/SDK.md#coverage-and-revocation) for row, text and JSON fragment handling.

### One task across a model reconnect

```mermaid
sequenceDiagram
    participant H as Host task
    participant M as Model connection
    participant P as Provider
    H->>M: Prompt and one scoped interface
    M-->>H: One structured operation
    H->>P: Validate and execute
    P-->>H: Result and host report
    H->>H: Recheck access and shape result
    H->>M: Tool data with original role
    alt Confirmed unavailable session
        H->>H: Open fresh connection and recheck access
        H->>M: Full transcript including the same result
    else Ambiguous model error
        H->>H: Stop and retain the execution report
    end
    opt Session active
        loop While the model requests the current page within budget
            M-->>H: Single-use continuation
            H->>H: Reauthorize and advance local cursor
            H->>M: Next segment as tool data
        end
        M-->>H: Final answer
        H->>H: Check coverage before accepting
    end
```

[ModelClient](toolplan/model.py) opens fresh connections by default. Persistent mode retains a prefix digest and expects the adapter to retain the messages and reply. An exact match permits a delta. A catalog change, divergent history or excess history size forces a fresh request. Reset drops history and preserves attempt accounting. A separate application-owned MCP or database connection can outlive every model session. The [Phase 4 experiment](docs/PHASE_4.md) measures transport and accepted context separately.

The [Phase 5 repository provider](scale/phase5_repository.py) searches a pinned CPython snapshot. It admits only selected regular source files, indexes identifier positions and returns path and line pairs. One read can lead to many local pages. A new revision invalidates the old index and its handles. The original [small repository example](examples/repository.json) remains available without an archive.

### Phase 5 provider boundaries

```mermaid
flowchart TD
    task["Host selects grant and task"] --> sdk["Direct call or compiled plan"]
    sdk --> stock["HTTP stock adapter"]
    stock -->|Optional| relay["Loopback relay"]
    stock --> origin["Stock service with cap of 32"]
    relay --> origin
    sdk --> tree["Read-only repository snapshot"]
    tree --> search["Direct scan or revision-bound index"]
    sdk --> sql["Read-only analytics"]
    sql --> duck["DuckDB partition counts"]
    sql --> sqlite["SQLite hourly counts"]
    sdk --> order["Single-order transaction"]
    order --> journal["Commit balance and journal together"]
    journal -->|Lost reply| stop["Stop with unknown outcome"]
    stop --> check["Reopen and inspect durable journal"]
    check -->|Confirmed state| suffix["Execute missing suffix"]
    check -->|Contradictory state| manual["Require host reconciliation"]
```

These are [research fixtures](docs/ENVIRONMENTS.md). Each provider supplies its own correlation checks, resource boundaries and independent verification. The checkout journal demonstrates one provider's recovery contract. MCP and native bindings alone cannot supply exactly-once effects.

## 6. State and recovery

**Working v3.** Each write waits for earlier steps. Later steps wait for that write. The [checkout plan](examples/checkout.json) opens a cart, adds two items and passes the final revision to checkout. [Opt-in retry handling](toolplan/resilience.py) retries eligible reads on a timeout or declared transient failure. A wrapped write timeout raises `OutcomeUnknown`. The runtime cannot roll back an earlier external effect.

**Phase 2 recovery flow.** The runtime returns an in-memory report. Durable recording and reconciliation belong to the host. For restart recovery, persist an operation identity before dispatch. A timed-out write may be retried within the run only when the host explicitly configures provider-backed idempotency. All other ambiguous writes stop with an unknown outcome. The diagram includes the host's reconciliation steps after the run ends.

```mermaid
stateDiagram-v2
    [*] --> Prepared
    Prepared --> Sent: Authorized and recorded
    Sent --> Confirmed: Provider confirms effect
    Sent --> Failed: Provider confirms rejection
    Sent --> Unknown: Timeout or lost acknowledgement
    Unknown --> Sent: Provider deduplicates same key and guards pass
    Unknown --> Reconcile: Block dependent work
    Reconcile --> Confirmed: Effect found
    Reconcile --> Failed: No effect verified
    Reconcile --> Paused: Still uncertain
    Confirmed --> [*]
    Failed --> [*]
    Paused --> [*]
```

Only a confirmed effect allows dependent execution to continue. A paused outcome requires reconciliation before another attempt. Deadlines and cancellation stop future work. A synchronous provider already running may still finish. Reports use the statuses `completed`, `failed`, `skipped` and `unknown`. After an aborted run the host decides where to resume. There is no automatic rollback.

### State lifetimes

| State | Lifetime and isolation |
|---|---|
| Compiled program | Cached per runtime and binding table. A prepared plan retains its original binding snapshot. Discard it when bindings or permissions change. An existing task session rejects a changed registry. |
| Reusable reads | One execution within a declared scope and snapshot. Clear before writes and discard at the end of the run. |
| Route measurements | V3 research selectors use bounded rolling histories. Phase 3 serving reads an optional immutable host bundle until expiry. Drift exclusions live in the serving selector instance. |
| Model history and handles | One conversation per ask. Handles expire within a principal, session and snapshot. Recheck grants at dispatch and page access. Close or reset to release provider history. |
| Operation record | Provider-owned durable storage. The Phase 5 checkout fixture validates recovery after a runtime restart. Production reconciliation remains host-specific. |

## 7. Verification and release criteria

The [release scorecard](FINAL_RELEASE_PLAN.md#4-proposed-release-scorecard) proposes **at least 20% fewer uncached input tokens per correct multi-step task versus scoped MCP**. This is a target. The three-task pilot showed 9,047 versus 9,334 uncached input tokens per correct answer, rounded. It has too few observations to establish the target or a reliable success-rate difference.

- **Phase 0** fixes workload definitions, eligible baselines, cost limits and reporting rules before the held-out evaluation.
- [Phase 4](docs/PHASE_4.md) tests direct calls, scoped catalogs, compact requests, output bounds, paging and session reset. Keep the same underlying tools and verify the expanded arguments and results.
- [Phase 5](docs/PHASE_5.md) checks provider behavior against independent oracles on loopback, local snapshots and disposable transactional fixtures.
- [Phase 6](docs/PHASE_6.md) compares tuned execution and replay usage on paired requests. The scripted pilot crosses full and compact schemas with fresh and persistent sessions. Actual model usage, autonomous work and live timing remain open.

For each route, sum `input − cached input` over all attempts and divide by correct tasks. Include failed attempts, repairs, retries and page requests. With zero correct tasks the ratio is undefined and the route fails the comparison. Compute savings as `1 − candidate / baseline`. Report missing usage explicitly.

Also publish total and generated tokens, peak single-turn input, model turns, sequential waits, MCP calls, provider attempts, SQL statements, bytes, elapsed time and success rate. The scorecard requires the lower 95% bound on the success-rate difference to exceed −2 percentage points and the upper bound on the median elapsed-time ratio to stay below 1.10. Keep model savings unproven until those conditions and the token target are met.

### Phase 6 measurement boundaries

```mermaid
flowchart TD
    A[Verify snapshots and frozen source] --> B[Build independent answers and shuffled schedule]
    B --> C[Calibrate routes and lock native or v2 for each shape]
    C --> D[Start independent workers and warm each session]
    D --> E[Time compilation through checked results]
    E --> F[Validate answers and record attempts, bytes and elapsed time]
    F --> G[Resample paired sessions for the critical execution gate]
    B --> H[Separate diagnostics, event and taxi regressions]
    H --> I[Replay transcripts outside the tool timer]
    G --> J[Execution decision]
    I --> K[Estimated token costs]
    L[Approved and metered model study] --> M[Usage and time per correct task]
    M --> N[Live token decision after independent validation]
    J --> O[Both decisions required for a release claim]
    N --> O
```

The [worker](scale/phase6_worker.py) compares scoped compact plans with the same plans dispatched via Streamable HTTP. It checks reply identity and downstream work before attributing an observed difference to transport. The [scorer](scripts/phase6_score.py) keeps diagnostic and historical cells out of the critical intervals. The [pilot](scale/phase6_live.py) validates an exact action before querying read-only data. The optional [Responses adapter](scripts/phase6_responses.py) forwards only qualifying counts from tool results. Its remote input checks add round trips and are included in end-to-end timing.

**Review status** — the [offline study](docs/PHASE_6.md) found lower replay costs than per-part MCP on multi-partition workflows and failed the critical execution gate. The [release plan](FINAL_RELEASE_PLAN.md#when-to-stop-optimizing) explains why fixed routing remains the default. Live validation and package publication remain open.
