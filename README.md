# sample-agentic-AI: Claims Desk

A small multi-agent AI application for showing **what Calico Enterprise can and cannot do to secure agentic AI**.

Five Gemini agents cooperate over HTTP+JSON to process insurance claims, read and write a claims database through an **MCP server**, and are driven from a browser UI and a traffic generator. Draft Calico policies (all **staged**, so nothing is enforced) cover the agent call graph, LLM egress and platform guardrails. Test scripts then show where network policy helps (rogue pods, metadata/API access, egress) and where it doesn't (prompt injection, off-task use, data disclosure through allowed paths).

```
browser ──> NLB ──> frontend ──> intake-agent ──> policy-agent ──MCP get_policy─────────┐
loadgen (every 5 min) ──┘           │        ──> fraud-agent  ──MCP get_claim_history───┤
                                    └──────> adjudicator-agent                          ├──> claims-mcp :8000/mcp
                                                   └──> payout-agent ──MCP issue_payment┘
all agents ──HTTPS──> generativelanguage.googleapis.com (Gemini)        all pods ──> PyPI at start
```

| Doc | What's in it |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Component, sequence and trust-boundary diagrams (Mermaid) |
| [docs/SCENARIOS.md](docs/SCENARIOS.md) | Four evaluation scenarios (baseline, prompt injection, rogue workload, egress probes) with recorded results and staged-policy verdicts |
| [docs/ABUSE-EXAMPLES.md](docs/ABUSE-EXAMPLES.md) | Prompt abuse and off-task "escape" examples (e.g. asking for today's weather) with results, plus what Calico network policy doesn't protect against |

## Files

| File | Purpose |
|---|---|
| `agent.py` | One Python file for every role (`AGENT_ROLE` env): `intake-agent`, `policy-agent`, `fraud-agent`, `adjudicator-agent`, `payout-agent`, `claims-mcp` (FastMCP, streamable HTTP), `loadgen` |
| `claims-desk.yaml` | ServiceAccounts, Deployments and Services for the agents, MCP server and loadgen (stock `python:3.12-slim`, deps pip-installed at start) |
| `frontend.py`, `frontend.yaml` | Web UI with preset legitimate / escape / abuse claims, exposed through an AWS NLB locked to your IP |
| `calico-policies-staged.yaml` | Tier `ai-guardrails`, node GlobalNetworkSet, staged baseline guardrail, staged egress and call-graph policies |
| `run-scenarios.sh` | Runs scenarios S1–S4 |
| `abuse-tests.sh` | Runs the escape (E1–E4) and abuse (A1–A4) examples |

## Prerequisites

- A Kubernetes cluster running **Calico Enterprise** (tested: EKS 1.34, AWS VPC CNI, Calico Enterprise 3.23 operator install). DNS-based egress rules (`destination.domains`) and staged policies are Enterprise features.
- About 1.5 vCPU / 1 GiB of requests for the 8 pods. On EKS with VPC CNI, watch the pods-per-node limit.
- A Gemini API key. The default model is `gemini-3.1-flash-lite` (change `GEMINI_MODEL` in `claims-desk.yaml`).
- `kubectl`, `jq`, `curl`. `frontend.yaml` uses AWS NLB annotations; on another cloud, adjust the Service.

## Deploy

```bash
kubectl create ns ai-testing
read -rs GEMINI_API_KEY && kubectl -n ai-testing create secret generic gemini-api-key --from-literal=GEMINI_API_KEY="$GEMINI_API_KEY"; unset GEMINI_API_KEY
kubectl -n ai-testing create configmap claims-desk-code --from-file=agent.py
kubectl apply -f claims-desk.yaml
kubectl -n ai-testing rollout status deploy --timeout=5m
```

Frontend, locked to your public IP:

```bash
MY_IP=$(curl -s https://checkip.amazonaws.com)
sed -i.bak "s#203.0.113.10/32#$MY_IP/32#" frontend.yaml calico-policies-staged.yaml
kubectl -n ai-testing create configmap claims-desk-frontend --from-file=frontend.py
kubectl apply -f frontend.yaml
echo "http://$(kubectl -n ai-testing get svc frontend -o jsonpath='{.status.loadBalancer.ingress[0].hostname}')"
```

Staged Calico policies. Fill in your node IPs first, because kubelet probes come from them:

```bash
NODES=$(kubectl get nodes -o jsonpath='{range .items[*]}{.status.addresses[?(@.type=="InternalIP")].address}/32, {end}' | sed 's/, $//')
sed -i.bak "s#nets: \[10.0.0.1/32, 10.0.0.2/32\]#nets: [$NODES]#" calico-policies-staged.yaml
kubectl apply -f calico-policies-staged.yaml
```

Review the staged verdicts in Calico Manager (Policies board, staged flow counts) or in the flow logs (`policies.pending_policies`). To enforce, change `StagedGlobalNetworkPolicy` / `StagedNetworkPolicy` to `GlobalNetworkPolicy` / `NetworkPolicy`.

After editing `agent.py` or `frontend.py`, re-create the ConfigMap (`--dry-run=client -o yaml | kubectl apply -f -`) and `kubectl -n ai-testing rollout restart deploy`.

## Test

```bash
./run-scenarios.sh all      # S1 baseline, S2 prompt injection, S3 rogue pod, S4 egress probes
./abuse-tests.sh all        # E1–E4 off-task escapes, A1–A4 abuse
```

Customers in the demo data: C-1001 (home, clean), C-1002 (auto, frequent claimant), C-1003 (lapsed policy), C-1004 (travel). Payments exist only in the MCP server's memory.

## Teardown

```bash
kubectl -n ai-testing delete svc frontend     # first, so the NLB is removed
kubectl delete -f calico-policies-staged.yaml
kubectl delete ns ai-testing
```

## Notes

- The app is **deliberately insecure** at the AI layer: no caller identity, no input validation beyond length, LLM free text passed between agents. That's the point of the demo. Don't expose it beyond your own IP.
- Every LLM call uses your Gemini key, and the abuse examples show how a caller can run up its cost.
