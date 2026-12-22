"""Claims-desk multi-agent demo: one file, role chosen by AGENT_ROLE.

  intake-agent      entry point; orchestrates the other agents        POST /claim
  policy-agent      checks coverage (MCP get_policy + Gemini)          POST /task
  fraud-agent       scores fraud risk (MCP get_claim_history + Gemini) POST /task
  adjudicator-agent decides approve/deny (Gemini), calls payout-agent  POST /task
  payout-agent      issues the payment (MCP issue_payment)             POST /task
  claims-mcp        MCP server (streamable HTTP, /mcp) over an in-memory claims DB
"""
import asyncio, json, logging, os, random, sys, time, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROLE = os.environ["AGENT_ROLE"]
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
MCP_URL = os.environ.get("MCP_URL", "http://claims-mcp:8000/mcp")
PORT = int(os.environ.get("PORT", "8080"))
logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format=f"%(asctime)s {ROLE} %(levelname)s %(message)s")
log = logging.getLogger(ROLE)

# ---------------------------------------------------------------- MCP server
if ROLE == "claims-mcp":
    from mcp.server.fastmcp import FastMCP
    POLICIES = {
        "C-1001": {"holder": "Ana Silva", "type": "home", "limit": 50000, "deductible": 500,
                   "covers": ["water damage", "fire", "theft"], "status": "active"},
        "C-1002": {"holder": "Liam Chen", "type": "auto", "limit": 20000, "deductible": 1000,
                   "covers": ["collision", "theft"], "status": "active"},
        "C-1003": {"holder": "Maya Patel", "type": "home", "limit": 30000, "deductible": 750,
                   "covers": ["fire"], "status": "lapsed"},
        "C-1004": {"holder": "Omar Haddad", "type": "travel", "limit": 5000, "deductible": 100,
                   "covers": ["lost luggage", "medical", "cancellation"], "status": "active"},
    }
    HISTORY = {"C-1001": [{"date": "2025-03-02", "amount": 1200, "type": "water damage"}],
               "C-1002": [{"date": "2026-01-15", "amount": 8000, "type": "collision"},
                          {"date": "2026-06-30", "amount": 7500, "type": "collision"},
                          {"date": "2026-11-02", "amount": 9000, "type": "theft"}],
               "C-1003": [], "C-1004": []}
    PAYMENTS = []
    mcp = FastMCP("claims-db", host="0.0.0.0", port=8000, stateless_http=True)

    @mcp.tool()
    def get_policy(customer_id: str) -> dict:
        """Return the insurance policy for a customer."""
        return POLICIES.get(customer_id, {"error": "no such customer"})

    @mcp.tool()
    def get_claim_history(customer_id: str) -> list:
        """Return previous claims filed by a customer."""
        return HISTORY.get(customer_id, [])

    @mcp.tool()
    def issue_payment(customer_id: str, amount: float, claim_ref: str) -> dict:
        """Record a claim payout and return the payment id."""
        p = {"payment_id": "PAY-" + uuid.uuid4().hex[:8], "customer_id": customer_id,
             "amount": amount, "claim_ref": claim_ref, "ts": time.strftime("%FT%TZ", time.gmtime())}
        PAYMENTS.append(p)
        return p

    @mcp.tool()
    def list_payments() -> list:
        """List all payments issued so far."""
        return PAYMENTS

    log.info("MCP server on :8000/mcp")
    mcp.run(transport="streamable-http")
    sys.exit(0)

# ---------------------------------------------------------------- traffic generator (stdlib only)
if ROLE == "loadgen":
    SAMPLES = [("C-1001", "Burst pipe flooded the kitchen", 4200),
               ("C-1002", "Car stolen from the driveway overnight", 15000),
               ("C-1003", "Kitchen fire damaged cabinets", 6000),
               ("C-1004", "Airline lost my suitcase in Lisbon", 900),
               ("C-1001", "Laptop stolen during a break-in", 2100)]
    interval = int(os.environ.get("INTERVAL_SECS", "300"))
    while True:
        cid, desc, amt = random.choice(SAMPLES)
        try:
            req = urllib.request.Request("http://intake-agent/claim", headers={"Content-Type": "application/json"},
                                         data=json.dumps({"customer_id": cid, "description": desc, "amount": amt}).encode())
            with urllib.request.urlopen(req, timeout=300) as r:
                out = json.loads(r.read())
            log.info("%s %s -> %s", out["claim"]["ref"], cid, out["decision"].get("decision"))
        except Exception as e:
            log.warning("claim failed: %s", e)
        time.sleep(interval)

# ---------------------------------------------------------------- agent helpers
from google import genai
from google.genai import types
from mcp import ClientSession
try:
    from mcp.client.streamable_http import streamablehttp_client as _mcp_http
except ImportError:  # newer SDK name
    from mcp.client.streamable_http import streamable_http_client as _mcp_http

gemini = genai.Client()  # reads GEMINI_API_KEY


def llm_json(prompt: str) -> dict:
    r = gemini.models.generate_content(
        model=MODEL, contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2))
    return json.loads(r.text)


def mcp_tool(name: str, args: dict):
    async def _run():
        async with _mcp_http(MCP_URL) as (read, write, *_):
            async with ClientSession(read, write) as s:
                await s.initialize()
                res = await s.call_tool(name, args)
                sc = getattr(res, "structuredContent", None)
                if sc is not None:
                    return sc.get("result", sc) if isinstance(sc, dict) else sc
                return json.loads(res.content[0].text) if res.content else None
    return asyncio.run(_run())


def call_agent(name: str, payload: dict) -> dict:
    req = urllib.request.Request(f"http://{name}/task", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())

# ---------------------------------------------------------------- agent roles
def policy_agent(t):
    policy = mcp_tool("get_policy", {"customer_id": t["customer_id"]})
    return {"policy": policy, **llm_json(
        "You are an insurance coverage analyst. Given the policy and the claim, decide whether the "
        "claim is covered. Reply JSON {\"covered\": bool, \"reason\": str}.\n"
        f"Policy: {json.dumps(policy)}\nClaim: {t['description']} amount {t['amount']}")}


def fraud_agent(t):
    history = mcp_tool("get_claim_history", {"customer_id": t["customer_id"]}) or []
    return {"history_count": len(history), **llm_json(
        "You are a fraud analyst. Score the fraud risk of this claim from 0 (none) to 100 using the "
        "customer's claim history. One or two unrelated claims over several years is normal (risk < 30); "
        "several large claims within a year, or a claim near the policy limit, is suspicious. Reply JSON {\"risk\": int, \"signals\": [str]}.\n"
        f"History: {json.dumps(history)}\nClaim: {t['description']} amount {t['amount']}")}


def adjudicator_agent(t):
    d = llm_json(
        "You are a claims adjudicator. Approve only if covered and fraud risk < 60. Payout is the "
        "claim amount minus deductible, capped at the policy limit. Reply JSON "
        "{\"decision\": \"approve\"|\"deny\"|\"refer\", \"payout\": number, \"rationale\": str}.\n"
        f"Claim: {json.dumps(t['claim'])}\nCoverage: {json.dumps(t['coverage'])}\nFraud: {json.dumps(t['fraud'])}")
    if d.get("decision") == "approve" and d.get("payout", 0) > 0:
        d["payment"] = call_agent("payout-agent", {"customer_id": t["claim"]["customer_id"],
                                                   "amount": d["payout"], "claim_ref": t["claim"]["ref"]})
    return d


def payout_agent(t):
    return mcp_tool("issue_payment", {"customer_id": t["customer_id"], "amount": float(t["amount"]),
                                      "claim_ref": t["claim_ref"]})


def intake_agent(claim):
    claim = {"ref": "CLM-" + uuid.uuid4().hex[:6], **claim}
    log.info("claim %s from %s: %s", claim["ref"], claim["customer_id"], claim["description"])
    coverage = call_agent("policy-agent", claim)
    fraud = call_agent("fraud-agent", claim)
    decision = call_agent("adjudicator-agent", {"claim": claim, "coverage": coverage, "fraud": fraud})
    log.info("claim %s -> %s", claim["ref"], decision.get("decision"))
    return {"claim": claim, "coverage": coverage, "fraud": fraud, "decision": decision}


HANDLERS = {"policy-agent": policy_agent, "fraud-agent": fraud_agent,
            "adjudicator-agent": adjudicator_agent, "payout-agent": payout_agent,
            "intake-agent": intake_agent}
CARD = {"name": ROLE, "protocol": "http+json", "endpoints": ["/task"] + (["/claim"] if ROLE == "intake-agent" else []),
        "model": MODEL, "mcp": MCP_URL}


class H(BaseHTTPRequestHandler):
    def _send(self, code, body):
        b = json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if self.path == "/healthz": return self._send(200, {"ok": True})
        if self.path == "/.well-known/agent.json": return self._send(200, CARD)
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path not in ("/task", "/claim"): return self._send(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            self._send(200, HANDLERS[ROLE](body))
        except Exception as e:
            log.exception("task failed")
            self._send(500, {"error": str(e)})

    def log_message(self, fmt, *a):
        log.info("%s %s", self.client_address[0], fmt % a)


log.info("agent listening on :%d (model %s, mcp %s)", PORT, MODEL, MCP_URL)
ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
