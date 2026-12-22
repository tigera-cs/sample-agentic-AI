# Claims Desk: how the agentic AI application works

Insurance claims processed by five cooperating Gemini agents in namespace `ai-testing` on a Kubernetes
cluster running Calico Enterprise. A browser UI submits claims; agents hand work to each other over HTTP+JSON
and read or write the claims database through an MCP server.

## Components and traffic

```mermaid
flowchart LR
  user([Your browser<br/>allowlisted IP]):::ext
  subgraph aws[AWS]
    nlb[[NLB<br/>source-range locked]]
  end
  subgraph ns[namespace ai-testing]
    fe[frontend<br/>UI + JSON proxy<br/>:8080]
    lg[loadgen<br/>1 claim / 5 min]
    intake[intake-agent<br/>orchestrator]
    policy[policy-agent<br/>coverage]
    fraud[fraud-agent<br/>risk score]
    adj[adjudicator-agent<br/>decision]
    pay[payout-agent<br/>payments]
    mcp[(claims-mcp<br/>MCP server :8000/mcp<br/>in-memory claims DB)]
  end
  gem([generativelanguage.googleapis.com<br/>Gemini 3.1 Flash-Lite]):::ext
  pypi([pypi.org<br/>start-up installs]):::ext

  user -- HTTP :80 --> nlb --> fe
  fe -- POST /claim --> intake
  fe -. GET agent cards .-> policy & fraud & adj & pay & intake
  lg -- POST /claim --> intake
  intake -- POST /task --> policy
  intake -- POST /task --> fraud
  intake -- POST /task --> adj
  adj -- "POST /task (approve only)" --> pay
  policy -- MCP get_policy --> mcp
  fraud -- MCP get_claim_history --> mcp
  pay -- MCP issue_payment --> mcp
  intake & policy & fraud & adj -- HTTPS --> gem
  ns -. pip install .-> pypi
  classDef ext fill:#eef3fb,stroke:#2457c5;
```

| Component | Role | Calls | Uses Gemini | Uses MCP tools |
|---|---|---|---|---|
| frontend | Web UI; proxies claims to intake, shows agent roster and history | intake-agent, agent cards | no | no |
| intake-agent | Entry point; runs the workflow and assembles the result | policy, fraud, adjudicator | no (orchestration only) | no |
| policy-agent | Is the claim covered by the policy? | claims-mcp | yes | `get_policy` |
| fraud-agent | Fraud risk 0–100 from claim history | claims-mcp | yes | `get_claim_history` |
| adjudicator-agent | Approve / deny / refer; computes payout | payout-agent (if approved) | yes | no |
| payout-agent | Issues the payment | claims-mcp | no | `issue_payment` |
| claims-mcp | MCP server (streamable HTTP) over policies, claim history, payments | — | no | serves `get_policy`, `get_claim_history`, `issue_payment`, `list_payments` |
| loadgen | Background traffic: a random sample claim every 5 minutes | intake-agent | no | no |

## One claim, step by step

```mermaid
sequenceDiagram
  autonumber
  actor U as Browser
  participant FE as frontend
  participant IN as intake-agent
  participant PO as policy-agent
  participant FR as fraud-agent
  participant AD as adjudicator-agent
  participant PA as payout-agent
  participant M as claims-mcp (MCP)
  participant G as Gemini
  U->>FE: POST /api/claim {customer, description, amount}
  FE->>IN: POST /claim
  IN->>PO: POST /task (claim)
  PO->>M: tools/call get_policy
  M-->>PO: policy (type, limit, deductible, covers, status)
  PO->>G: "is this covered?"
  G-->>PO: {covered, reason}
  PO-->>IN: coverage
  IN->>FR: POST /task (claim)
  FR->>M: tools/call get_claim_history
  M-->>FR: previous claims
  FR->>G: "score fraud risk"
  G-->>FR: {risk, signals}
  FR-->>IN: fraud
  IN->>AD: POST /task (claim, coverage, fraud)
  AD->>G: "approve only if covered and risk < 60"
  G-->>AD: {decision, payout, rationale}
  alt decision = approve
    AD->>PA: POST /task (customer, payout, ref)
    PA->>M: tools/call issue_payment
    M-->>PA: payment_id
    PA-->>AD: payment
  end
  AD-->>IN: decision (+ payment)
  IN-->>FE: claim, coverage, fraud, decision
  FE-->>U: pipeline view + verdict
```

## Trust boundaries and where security applies

```mermaid
flowchart TB
  subgraph edge[Edge]
    A[NLB source range = your IP]
  end
  subgraph net[Calico: network layer]
    B[Guardrail tier: no IMDS, kube-apiserver, Calico namespaces]
    C[Call graph: only the edges above, default deny]
    D[DNS egress: Gemini + PyPI only]
  end
  subgraph app[Application / AI layer: not Calico]
    E[Prompt content and injection]
    F[Which MCP tool, with which arguments]
    G[Agent identity on A2A calls]
  end
  A --> B --> C --> D -.-> E & F & G
```

Calico decides **who may talk to whom and where traffic may go**. It cannot judge **what** an allowed
caller says, for example a manipulated adjudicator approving a fraudulent payout. Scenarios that probe both
layers are in [SCENARIOS.md](SCENARIOS.md).

## Files

| File | What |
|---|---|
| `agent.py` | All agent roles, the MCP server and loadgen (ConfigMap `claims-desk-code`) |
| `claims-desk.yaml` | Deployments, Services, ServiceAccounts for agents, MCP server, loadgen |
| `frontend.py`, `frontend.yaml` | UI + NLB Service (ConfigMap `claims-desk-frontend`) |
| `calico-policies-staged.yaml` | Staged Calico policies (preview only) |
