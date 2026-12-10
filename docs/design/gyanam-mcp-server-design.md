# Gyanam MCP Server — Design Document

> Status: proposal, not authorized for build-out.
> Prepared: 2026-10-02
> Companion: `evidence-export-implementation-plan.md`

---

## 1. Problem statement

Gyanam collects rich, structured evidence about GPU hardware faults — decoded
CPER records, Redfish telemetry, diagnostic log bundles, baseline snapshots —
but that evidence is currently only accessible through its web UI and a set of
HTTP REST endpoints designed for the browser. When a customer files a support
ticket about a GPU fault, they are manually packaging whatever they can find and
attaching it to a ticket on the external Jira instance (ontrack.amd.com). AMD
engineers receive incomplete or stale diagnostic data, which limits root-cause
accuracy and slows RMA Failure Analysis. The evidence Gyanam already holds is
not reaching the people who need it.

There are two separate but related problems:

1. **Evidence delivery** — the bundle of fault evidence Gyanam produces needs to
   reach the customer's support ticket automatically, at fault time, without
   manual intervention.

2. **Agentic integration** — customers increasingly operate AI agents for
   infrastructure management and incident response. Those agents cannot use
   Gyanam's REST API without custom integration code: they must handle CSRF
   token scraping, session management, and opaque HTTP responses. Gyanam's
   evidence is invisible to agent frameworks.

Exposing Gyanam as a Model Context Protocol (MCP) server solves both problems
with a single addition to the system.

---

## 2. What MCP is and why it fits

The Model Context Protocol is an open standard for exposing capabilities to AI
agents as typed, self-describing tools. An agent that connects to an MCP server
receives a `tools/list` response enumerating what the server can do, with typed
argument schemas and descriptions. The agent calls tools by name with structured
arguments and receives structured results. No session management, no CSRF, no
HTML parsing.

Gyanam as an MCP server means any agent — the customer's own infrastructure
copilot, a Jira agent, or Gyanam's own internal triage sidecar — can call
Gyanam's capabilities natively, in the same way it calls any other tool. Adding
Gyanam to an agent that already uses a Jira MCP server is a configuration
change, not an integration project.

The critical constraint for Gyanam is that it is an on-premise deployment:
nothing leaves the customer's network. The MCP server runs as a container on the
same Docker Compose stack as the rest of Gyanam, accessible only on the local
container network. It is not a cloud service. This is consistent with Gyanam's
existing security posture and with how customers already operate it.

---

## 3. What Gyanam's MCP server exposes

The MCP server is read-only. It exposes Gyanam's already-collected evidence as
queryable tools. No write tools, no collection triggers, no fleet control-plane
actions are exposed. Bundle assembly and diagnostic log collection are triggered
internally by Gyanam's own `AlertManager` — not by an external agent.

### 3.1 Bundle discovery tools

These are the tools a customer's Jira agent uses to find and retrieve evidence
bundles.

```
list_ready_bundles(node, window_start, window_end)
    → [{bundle_id, incident_id, node, timestamp, status, size_bytes}]

get_bundle_path(bundle_id)
    → {path, filename, size_bytes, manifest_summary}

get_bundle_manifest(bundle_id)
    → full manifest.json contents (scope, evidence present/absent,
      dme_enrichment_available, scope_method, collection_summary)
```

### 3.2 Evidence query tools

These are the tools Gyanam's bundling agent uses to investigate a fault before
committing to a collection scope. They are also available to customer agents for
their own incident reasoning.

```
get_cper_status(alert_id)
    → decoded CPER JSON (IP block, UMC location, ACA registers,
      error class, sub-block error code, section count)

get_alert_history(node, hours, severity, limit)
    → recent alerts for the node (timestamps, message_ids,
      origin_of_condition, severities)

check_availability(node, sensor_names, window_start, window_end)
    → which sensors have InfluxDB data in the window, and how far
      back coverage extends per sensor

get_metric_history(node, sensor_names, hours, gpu_index)
    → time-series summaries (min/max/avg/last/trend) per sensor

get_fleet_metric_snapshot(sensor_name, hours)
    → latest per-GPU reading across all nodes
```

### 3.3 What is not exposed

- Write tools (log collection triggers, target management, subscription creation)
- Raw BMC credentials or decrypted secrets
- Arbitrary InfluxDB query passthrough — all telemetry queries are parameterized
  by node, sensor name, and time window. No free-form Flux query surface.

---

## 4. How evidence bundles are produced

Bundles are assembled automatically by Gyanam — the customer's agent discovers
and retrieves them, it does not trigger their creation. The evidence window
closest to fault time is the most valuable; waiting for manual collection risks
the window expiring before it is captured.

The `AlertManager` fires automatically on every Critical and Warning alert.
Bundle assembly attaches to the same trigger, running in parallel with the CPER
enrichment worker that already operates on every alert. The bundling agent
begins its investigation as soon as the CPER decode completes.

### 4.1 The bundling agent

The bundle is not produced by a deterministic pipeline with a fixed metric
selection and a fixed window. It is produced by an agent that investigates
the fault iteratively using Gyanam's MCP evidence query tools, then commits
to a collection scope based on what it finds.

The investigation path cannot be fully specified in advance because the CPER
content — and therefore the relevant metrics, the appropriate window, and the
right scope — is not knowable from the alert alone. A two-section CPER
(VR fault + ECC on the same die) leads to a different investigation than a
single-section thermal CPER. An alert with no CPER leads to a different
investigation again. The agent adapts its path to what it finds at each step.

The agent is given:
- The alert (severity, message_id, origin_of_condition, occurred_at)
- Access to Gyanam's MCP evidence query tools (read-only)
- A system prompt establishing the hardware glossary, investigation discipline,
  and BundleSpec output schema

The agent calls tools iteratively until it has enough to commit to a
`BundleSpec` — an explicit, reasoned collection plan. The collector then
executes the BundleSpec deterministically with no further reasoning.

### 4.2 MCP tools available to the bundling agent

```
get_cper_status(alert_id)
    → decoded CPER: IP block, UMC location, ACA registers, error class,
      section count, per-section severity

get_alert_history(node, hours, severity, limit)
    → recent alerts for the node: timestamps, message_ids,
      origin_of_condition, severities

check_availability(node, sensor_names, window_start, window_end)
    → which sensors have InfluxDB data in the window, and how far back
      coverage extends per sensor

get_metric_history(node, sensor_names, hours, gpu_index)
    → time-series summaries (min/max/avg/last/trend) per sensor

get_fleet_metric_snapshot(sensor_name, hours)
    → latest per-GPU reading across all nodes — for fleet/rack isolation
```

### 4.3 BundleSpec — the agent's output

The agent's investigation concludes with a `BundleSpec` — a structured,
schema-validated document that the collector executes:

```json
{
  "window_start": "2026-07-20T16:50:00Z",
  "window_end":   "2026-07-20T17:25:00Z",
  "node":         "ARQ-1027",
  "gpu_index":    3,
  "sensors": [
    {"name": "hbm_voltage_volts",         "rationale": "VR undervoltage fault"},
    {"name": "vr_status",                 "rationale": "VR fault state tracking"},
    {"name": "correctable_ecc_error_count","rationale": "ECC consequence of undervoltage"},
    {"name": "hbm_vr_temperature",        "rationale": "thermal context for VR fault"},
    {"name": "vr_status",                 "rationale": "fleet isolation — all GPUs nominal"}
  ],
  "scope_rationale": "HBM_B VR undervoltage fault on OAM_3. ECC jump coincides
                      with fault onset — consequence not independent degradation.
                      Voltage step was sudden at T-8min. Fault isolated to OAM_3,
                      all other GPUs nominal. Window covers 30min pre-fault baseline
                      plus full fault event.",
  "hypothesis":      "probable VR undervoltage fault causing HBM ECC consequence",
  "evidence_types":  ["cper", "telemetry_csv", "diagnostic_tar", "baseline"],
  "dme_check":       true
}
```

The `scope_rationale` and `hypothesis` are recorded verbatim in the manifest.
They are labelled as the agent's hypothesis, not as confirmed findings. The
raw evidence is always present in the bundle alongside the interpretation.

### 4.4 Evidence types collected against the BundleSpec

Six evidence types, collected against the agent's explicit instructions:

| Tier | Evidence | Source |
|---|---|---|
| Fault | Decoded CPER | `cper_worker.py` → `cper_decoded` JSONB |
| Fault | Raw BMC alert event | `raw_data` JSONB on `Alert` model |
| Fault | Diagnostic log tar.gz | Redfish `LogService.CollectDiagnosticData` |
| Telemetry | Time-series metrics CSV, scoped per BundleSpec sensors and window | InfluxDB (33 OOB measurements) |
| Telemetry | DME counters (opportunistic) | InfluxDB — only if `GPU_AFID_ERRORS` / violation metrics present |
| Context | Baseline log snapshot | `log_baseline.py` via `LogCursor` |

DME is never a dependency. The agent checks availability and includes DME
metrics in the BundleSpec if present; the manifest records
`dme_enrichment_available` accordingly.

### 4.5 Bundle manifest

Every bundle includes `manifest.json` recording:
- `bundle_spec` — the full BundleSpec as produced by the agent
- `scope_rationale` — the agent's verbatim reasoning for the scope chosen
- `hypothesis` — the agent's probable fault hypothesis, labelled as such
- `evidence_present` / `evidence_absent` — which types were collected
- `dme_enrichment_available` — whether DME metrics were included
- `collection_summary` — bundle status: `complete`, `partial`, or `failed`
- `agent_confidence_tier` — `full`, `partial`, or `grounded` (see Section 7)

The manifest is what makes the bundle defensible evidence rather than a pile
of files. An AMD FA engineer can follow the agent's reasoning step by step,
confirm or override any part of it, and re-query Gyanam for a wider window
if needed — the underlying data is retained subject to InfluxDB retention.

---

## 5. How bundles reach customer Jira tickets

### 5.1 The CSFP ticket flow

Customer support tickets at AMD flow through a system called CSFP (Customer
Steering Forum Project). The flow is:

```
Customer files ticket on ontrack.amd.com (external Jira)
        ↓
CSFP automated sync (runs throughout the day, one-day lookback)
copies: description, comments, attachments, field mappings
        ↓
CSFP internal Jira space (AMD single source of truth for all customer work)
        ↓
dsf-tool promote-from-csfp
        ↓
AMD engineering spaces (PLAT, DPEG, etc.) as child tickets
```

Crucially, **attachments sync automatically from ontrack to CSFP**. This means
a bundle attached to the customer's ontrack ticket reaches AMD's internal CSFP
ticket without any AMD-side action. The customer attaches once; AMD engineering
receives it.

### 5.2 The attachment flow

```
Gyanam generates bundle automatically on Critical alert
        ↓
bundle.tar.gz at well-known local path, bundle_id recorded in bundle_store
        ↓
Customer's Jira agent:
  list_ready_bundles(node, window)    ← Gyanam MCP (read-only)
  get_bundle_path(bundle_id)          ← Gyanam MCP (returns filesystem path string)
  attach_to_ticket(ontrack_key, path) ← Jira MCP pointing at ontrack.amd.com
        ↓
CSFP sync picks up the attachment automatically
AMD engineering has the evidence
```

### 5.3 Binary transfer and the MCP protocol constraint

MCP has no native client-to-server binary transfer — tool arguments are plain
JSON. The correct pattern, used by production Jira MCP servers (mcp-atlassian-
attachments v0.22.0+, Docker Hub Atlassian MCP server), is:

1. `get_bundle_path()` returns a **filesystem path string** — a handful of tokens,
   no binary in the MCP JSON-RPC layer.
2. The orchestrating agent passes that path string to the Jira MCP tool's
   `attachments` parameter.
3. The Jira MCP server process reads the file from disk and POSTs it to the
   Jira REST API as `multipart/form-data`.

Binary data never enters any JSON-RPC message or the LLM context window. This
requires Gyanam and the Jira MCP server to share a filesystem — which is true
for the standard on-premise deployment where both run locally. For remote HTTP
MCP deployments, the alternative is for `get_bundle_path()` to return a
presigned internal download URL instead of a local path.

Security note: the file-path pattern in Jira MCP attachment tools is subject to
path traversal if the path parameter is not constrained. Pin to
mcp-atlassian-attachments v0.22.0+ which addresses CVE-2026-77247, and restrict
the allowed base directory to Gyanam's bundle output directory.

### 5.4 Why the customer's agent owns the attachment decision

Jira ticket structure, project keys, field conventions, and workflow rules vary
significantly per customer. Gyanam has no knowledge of these — it knows about
GPU faults, not about how a given customer's support process is organized.

The customer's Jira agent already understands their ticket structure. It knows
which project to file against, which fields are required, whether a ticket
already exists for this incident, and how to link related issues. Gyanam
exposing the bundle via MCP and leaving the attachment decision to the
customer's agent is the correct division of responsibility: Gyanam provides the
evidence, the customer's agent decides what to do with it.

---

## 6. The bundling agent's investigation

The bundling agent runs in a separate sidecar container using a customer-sourced
LLM. No model is bundled or assumed. Configuration is entirely via environment
variables (`LLM_MODEL`, `LLM_URL`, `LLM_API_KEY`), supporting vLLM on ROCm
(recommended for AMD Instinct customers — fully on-premise), Ollama, or any
OpenAI-compatible endpoint.

### 6.1 What makes the investigation genuinely agentic

The investigation path cannot be fully specified in advance. The CPER content
is not knowable from the alert alone, and what the CPER reveals materially
changes which metrics matter, whether ECC is independent or consequential, and
what window the evidence should cover. Each tool call produces a result that
determines what to call next. The agent decides the investigation path; the data
drives those decisions.

This is distinct from a structured LLM call with pre-packaged context. The
agent has access to tools and uses them iteratively. A single call with a
fixed prompt is not agentic; a tool-calling loop that adapts based on findings
is.

### 6.2 Example investigation paths

The following examples illustrate how the same set of tools leads to different
investigations depending on what the agent finds. These are representative
patterns, not fixed pipelines.

**VR fault with cascade ECC**
```
get_cper_status → two sections: VR undervoltage + ECC on same die
check_availability(hbm_voltage, vr_status, ecc, hbm_vr_temp, T-4h)
get_metric_history(ecc, gpu_index=3) → ECC jumped at fault time, zero before
get_metric_history(hbm_voltage, gpu_index=3) → sudden voltage step at T-8min
get_metric_history(vr_status, all GPUs) → only OAM_3 affected
→ BundleSpec: OAM_3, T-30min, VR + ECC as consequence, isolated fault
```

**Thermal alert with no CPER**
```
get_cper_status → no CPER for this alert type
check_availability(gpu_die_temp, gpu_power, hbm_vr_temp, T-2h)
get_metric_history(gpu_die_temp, gpu_index=7, hours=2) → gradual rise over 90min
get_fleet_metric_snapshot(gpu_die_temp) → GPU 7 is 22°C above server average
get_metric_history(gpu_die_temp, all GPUs) → only GPU 7 rising
get_alert_history(ARQ-1027, hours=24) → two previous thermal warnings on GPU 7
→ BundleSpec: OAM_7, T-2h, thermal family, recurring pattern noted
```

**Retimer fault that expands to rack scope**
```
get_cper_status → PCS_XGMI, link failure
check_availability(retimer_link_metrics, T-6h)
get_metric_history(retimer_link_metrics, gpu_index=2, hours=6)
  → FOM declining 180→45 over 4 hours, 8 data points — gradual assertion valid
get_fleet_metric_snapshot(retimer_link_metrics)
  → two other nodes in same rack also showing FOM decline
get_alert_history(node=None, hours=4) → three nodes, same rack, similar timing
→ BundleSpec: rack-level, three nodes, T-6h, rack signal integrity hypothesis
```

**Health rollup where agent works backward to root cause**
```
get_cper_status → no AMD sections, generic platform error
get_alert_history(ARQ-1027, hours=1) → 23 alerts in 8 minutes
  → earliest: OAM_5 VR fault at T-7min, then thermal, power, health rollup
get_cper_status(earliest_alert_id) → VR VOUT_OV_FAULT on OAM_5 HBM_A
check_availability(hbm_voltage, vr_status, gpu_power, T-2h)
get_metric_history(hbm_voltage, gpu_index=5) → nominal until step up at fault
get_metric_history(gpu_power, all GPUs) → spike on OAM_5 only
→ BundleSpec: OAM_5, T-2h, VR overvoltage as root, 23 alerts grouped as
              cascade with full list preserved — nothing suppressed
```

**ECC fault where DME extends the window**
```
get_cper_status → UMC correctable ECC, socket 0, AID die 2, channel 7
check_availability(ecc, gpu_die_temp, hbm_voltage, T-4h)
  → OOB metrics: T-4h. GPU_AFID_ERRORS (DME): T-6h
get_metric_history(ecc, gpu_index=4, hours=4) → ECC climbing for 3.5h
get_metric_history(GPU_AFID_ERRORS, afid_index=[derived], hours=6)
  → AFID counter incrementing from T-5.5h — predates OOB ECC data
→ BundleSpec: OAM_4, T-6h anchored to AFID onset, ECC + AFID counters,
              note: OOB ECC covers T-4h, AFID extends story to T-6h
```

### 6.3 Constraints that apply to all investigation paths

**Never suppress, only group (cascade cases).** When the agent identifies
probable cascade consequences, all alerts are included in the bundle regardless.
The grouping is a hypothesis — "probable root cause," "possible cascade" —
alongside the complete alert list. Language in the manifest must reflect this:
"probable" and "possible" are required; "confirmed" is not permitted. An
engineer overrides a wrong grouping in 30 seconds; a suppressed independent
fault costs weeks of missed RMA.

**Minimum data threshold before asserting gradual degradation (retimer cases).**
Gyanam stores 15-minute and hourly downsampled data. A step-change failure
between two samples appears as a gradual slope at that resolution. The agent
must not assert "gradual" on fewer than 6 data points spanning less than 1
hour. Below this threshold the BundleSpec records "insufficient data to
determine trajectory." Raw FOM readings with timestamps are always included in
the bundle so the FA engineer can assess sampling density independently.

**All outputs are hypotheses.** The `hypothesis` field in the BundleSpec, and
all interpretive text in the manifest, are labelled as the agent's probable
assessment. Raw evidence is always present alongside every interpretation. An
AMD FA engineer should never need to trust the agent's conclusion — they should
be able to verify it from the bundle in under a minute.

---

## 7. The agent system prompt

The system prompt is the most important implementation artifact for the bundling
agent. It is what gives the agent its investigation discipline — without it the
model has no basis for deciding what to call next or when it has gathered enough
to commit to a BundleSpec. A weak model with a well-designed system prompt
produces a better BundleSpec than a strong model with a vague one.

**Nothing in the system prompt exists on main today.** The content must be
written as new work. The knowledge it encodes is already present in the codebase
as Python — it needs to be translated into prompt form.

### 7.1 What the system prompt must contain

The system prompt provides context that enables reasoning — not a procedure
that replaces it. If the prompt encodes an explicit investigation sequence
(call this first, then branch on that), the model is following a script. That
is a structured LLM call, not an agentic flow. The prompt teaches the model
what it needs to reason well; the investigation path emerges from what it finds.

**Hardware glossary** — the decoding knowledge currently encoded as Python
constants in `amd_cper_sections.py` and `cper_decoder.py`, expressed as natural
language the model can apply to tool outputs:

- OAM_N = GPU N (0–7)
- IP block meanings: UMC = HBM memory, PCS_XGMI = xGMI link, SMU family =
  GFX/SDMA/MMHUB/VCN/JPEG (sub-block unresolvable from CPER alone)
- VR status bit definitions: 2048 = nominal; specific bits encode fault type
- Retimer FOM: 0–255, higher is better, below ~100 indicates poor signal margin
- CPER section severity meanings, alert MessageId semantics
- UMC location fields: socket_id, aid_die_id, channel, umc_instance

**Tool semantics** — what each MCP tool returns and what its outputs mean for
the investigation, so the model can decide whether a result warrants a follow-up
call and what that call should be. Not which tool to call first — what each
result tells the agent about the fault.

**BundleSpec schema** — the exact JSON structure required as final output, with
field definitions and type constraints. The Pydantic validator enforces this;
the prompt teaches it. The model must understand what each field means and what
constitutes a well-justified entry — particularly `scope_rationale`, which
should explain the investigation findings that drove each scope decision.

**Safety constraints** — the boundaries established in Section 6.3, framed as
what the agent must never do rather than what it must do:
- Never suppress alerts — all alerts are included in the bundle regardless of
  the agent's grouping hypothesis
- Never assert "gradual" on fewer than 6 data points spanning less than 1 hour
- Never use "confirmed" — all interpretive output is a hypothesis

**Worked examples** — the five investigation paths from Section 6.2, presented
as few-shot examples showing what good investigation looks like for different
fault types. These teach investigation quality without prescribing the path.
The model sees what a complete, well-reasoned BundleSpec looks like and what
reasoning led to it — it does not receive a flowchart to follow.

### 7.2 What the system prompt does not contain

- AMD-internal lookup tables (sub-block error code → component name). These
  are SoC/version-specific, not in public headers, and should not be asserted
  by the model. The prompt explicitly instructs the agent to surface the raw
  sub-block error code and note it requires AMD internal lookup, rather than
  guessing.
- AFID→FRU mappings. Same constraint — these are AMD-internal and cannot be
  distributed to customers in a prompt.
- Any instruction to make definitive conclusions. The prompt reinforces
  throughout that the agent produces hypotheses for engineer review.

### 7.3 Relationship to existing code

The hardware glossary content can be derived directly from:
- `_IPID_IP_BLOCK` table in `amd_cper_sections.py`
- `_ACA_REG_NAMES` register name mapping in `amd_cper_sections.py`
- `_decode_mca_status` bit definitions in `amd_cper_sections.py`
- The `HARDWARE_GLOSSARY` string from the `agentic_analysis_tool_prototype`
  branch's `agent/agent.py` — a useful reference, not directly usable as-is
  since it was written for single-alert triage, not bundling investigation

The investigation discipline and BundleSpec schema are new — they do not exist
in any current code or branch and must be designed from the investigation
patterns established in this document.

---

## 8. Quality enforcement for the customer-sourced model

Because the LLM is customer-sourced and its quality is not known in advance,
the BundleSpec produced by the agent is validated in Python before the collector
executes it.

**Layer 1 — BundleSpec schema validation.** The BundleSpec is validated against
a Pydantic model defining required fields, allowed values, and type constraints
before it is accepted. A BundleSpec that fails validation triggers one retry
with the validation errors appended to the prompt. If the retry also fails,
the agent falls back to a default BundleSpec derived deterministically from the
CPER IP block and alert timestamp — no LLM scope, but collection still proceeds.

**Layer 2 — Contradiction checking.** Python checks the BundleSpec against
facts that are verifiable without the LLM: that the claimed `gpu_index` matches
the OAM number in `origin_of_condition`, that the `window_start` predates
`occurred_at`, and that every sensor in `sensors` exists in the metrics schema.
Contradictions trigger one retry with the specific violations listed. Persisting
contradictions cause the affected fields to be replaced with safe defaults.

**Layer 3 — Confidence tiers.** The BundleSpec is tagged with one of three
tiers recorded in the manifest:

- `full` — schema-valid, no contradictions, agent scope and rationale used
- `partial` — contradictions detected and corrected; affected fields replaced
  with safe defaults, rationale flagged as partially overridden
- `grounded` — agent failed entirely; default deterministic scope used,
  no agent rationale in manifest

A `grounded` bundle is still useful — it captures the fault-tier evidence
(CPER, raw alert, diagnostic tar.gz, baseline) and a conservative metric
selection from the CPER IP block. The operator has the evidence; they just
do not have the agent's reasoned scope or hypothesis.

If `LLM_MODEL` is not configured, the agent is skipped entirely and the
collector uses the default deterministic scope. The bundle is produced
regardless.

---

## 9. LLM configuration

The LLM is customer-sourced — no model is bundled or assumed. Customers
configure their endpoint through the Gyanam web UI at **⚙️ Settings → 🤖 Agent LLM**
(`/settings/llm`), or via environment variables in `.env`.

### 9.1 Web UI (`/settings/llm`)

The settings page allows operators to configure:

- **Model string** — encodes the provider (e.g. `openai/meta-llama/Llama-3-70b-Instruct`
  for vLLM on ROCm, `ollama/llama3` for local Ollama, `gpt-4o` for OpenAI)
- **Base URL** — required for vLLM and Ollama; leave blank for cloud providers
- **API key** — encrypted at rest using the same Fernet key that protects BMC
  credentials; retained across saves when left blank
- **SSL verification** — disable for self-signed certs (common on local vLLM)
- **Max investigation steps** — tool-calling iterations before fallback (1–50)

A **Test Connection** button fires a minimal `litellm.completion(max_tokens=1)`
call to verify the endpoint responds before saving. This surfaces misconfiguration
immediately rather than silently degrading to grounded-fallback mode.

Settings are persisted in the `agent_settings` SQLite table. The agent sidecar
reads from the DB on startup, falling back to `LLM_MODEL` / `LLM_URL` /
`LLM_API_KEY` environment variables if no DB row exists.

### 9.2 Priority order

1. `agent_settings` row in SQLite (set via the UI)
2. `LLM_MODEL` / `LLM_URL` / `LLM_API_KEY` environment variables
3. `None` — grounded-fallback mode (bundles still produced, no LLM reasoning)

DB settings win when present, so operators can reconfigure the LLM endpoint
without restarting the container.

### 9.3 Supported providers

Any LiteLLM-compatible endpoint works. Recommended for AMD Instinct customers:

| Provider | Model string | Notes |
|---|---|---|
| vLLM on ROCm | `openai/meta-llama/Llama-3-70b-Instruct` | Fully on-premise; set Base URL to the vLLM endpoint |
| Ollama | `ollama/llama3` | Local, no GPU required; no API key needed |
| OpenAI | `gpt-4o` | Cloud; requires API key |
| Anthropic | `claude-3-5-sonnet-20241022` | Cloud; requires API key |
| Azure OpenAI | `azure/gpt-4o` | Set Base URL to Azure endpoint |

---

## 8. What does not change

The Gyanam REST API, web UI, Grafana dashboards, Redfish collection, InfluxDB
storage, alert subscriptions, and CPER decode pipeline are all unchanged. The
MCP server is an additive container on the same Docker Compose stack. The agent
sidecar is a separate container that is skipped if no LLM is configured.

Customers who do not want any of this continue to use Gyanam exactly as today.

---

## 9. Open questions

1. **`AFID_SAG.json` distribution** — the design references this AMD-internal
   file for AFID→FRU mapping. How does it reach customer deployments, and can
   it be distributed as part of Gyanam or does it require a separate mechanism?

2. **Bundle partial vs. failed threshold** — at what fraction of unavailable
   sensors does the manifest status become `failed` rather than `partial`?

3. **ADO path** — some customers file on Azure DevOps rather than ontrack Jira.
   CSFP syncs from ADO too, but the Gyanam-side attachment client needs a
   separate implementation behind the same interface. Which customers use ADO?

4. **InfluxDB retention and bundle TTL** — bundles reference a telemetry window.
   If the InfluxDB data expires before the bundle is used, the bundle is
   incomplete. Bundle TTL should be coordinated with InfluxDB retention policy,
   which is customer-specific.

5. **Phase 0 correctness** — the incident correlation modules (`correlator.py`,
   `evidence.py`, `engine.py`, `worker.py`) do not exist on main and need to be
   designed and written before bundling is reliable. The chronological ordering
   inversion and absolute UTC window anchoring issues flagged in the companion
   implementation plan must be resolved before any agentic flow that reasons
   over multi-alert incidents can be trusted.
