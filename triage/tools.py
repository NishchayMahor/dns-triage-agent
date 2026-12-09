"""Tools the triage agent can call. All data comes from public sources:
public DNS (1.1.1.1), rdap.org and crt.sh. Nothing here talks to any private system."""
import json
import time

import dns.exception
import dns.resolver
import httpx

_resolver = dns.resolver.Resolver(configure=False)
_resolver.nameservers = ["1.1.1.1", "8.8.8.8"]
_resolver.lifetime = 4.0

HTTP = httpx.Client(timeout=30.0, headers={"User-Agent": "dns-triage-demo/0.1"}, follow_redirects=True)


def registered_domain(domain: str) -> str:
    parts = domain.strip(".").lower().split(".")
    return ".".join(parts[-2:])


def resolve(domain: str, rtype: str = "A") -> dict:
    try:
        ans = _resolver.resolve(domain, rtype)
        return {"domain": domain, "type": rtype, "status": "NOERROR",
                "answers": [r.to_text() for r in ans], "ttl": ans.rrset.ttl}
    except dns.resolver.NXDOMAIN:
        return {"domain": domain, "type": rtype, "status": "NXDOMAIN", "answers": []}
    except dns.resolver.NoAnswer:
        return {"domain": domain, "type": rtype, "status": "NOERROR", "answers": []}
    except dns.resolver.NoNameservers:
        return {"domain": domain, "type": rtype, "status": "SERVFAIL", "answers": []}
    except dns.exception.Timeout:
        return {"domain": domain, "type": rtype, "status": "TIMEOUT", "answers": []}


def rdap(domain: str) -> dict:
    reg = registered_domain(domain)
    r = HTTP.get(f"https://rdap.org/domain/{reg}")
    if r.status_code == 404:
        return {"domain": reg, "registered": False}
    r.raise_for_status()
    return r.json()


def cert_history(domain: str) -> list | dict:
    reg = registered_domain(domain)
    r = HTTP.get("https://crt.sh/", params={"q": reg, "output": "json"})
    r.raise_for_status()
    return r.json()


BREAKER = {"enabled": False, "down_until": 0.0, "cooldown": 300.0}


def cert_history_v2(domain: str) -> dict:
    """v2: short timeout, one retry, and a summary instead of the raw crt.sh dump.
    v3 adds a circuit breaker: after crt.sh fails, skip it for a few minutes instead of paying the timeout again."""
    reg = registered_domain(domain)
    if BREAKER["enabled"] and time.time() < BREAKER["down_until"]:
        return {"domain": reg, "unavailable": True, "skipped": True,
                "note": "crt.sh failed in the last few minutes, so this lookup was skipped. Decide with the other evidence."}
    last = None
    for attempt in range(2):
        try:
            r = HTTP.get("https://crt.sh/", params={"q": reg, "output": "json"}, timeout=8.0)
            if r.status_code >= 500 or r.status_code in (404, 429):
                last = f"HTTP {r.status_code}"
                time.sleep(1.5)
                continue
            r.raise_for_status()
            rows = r.json()
            names = sorted({n for row in rows for n in row.get("name_value", "").split("\n")})
            dates = sorted(row["not_before"] for row in rows if row.get("not_before"))
            return {"domain": reg, "certs": len(rows), "first_seen": dates[0] if dates else None,
                    "last_seen": dates[-1] if dates else None, "distinct_names": len(names),
                    "sample_names": names[:10], "issuers": sorted({row.get("issuer_name", "")[:60] for row in rows})[:5]}
        except httpx.TimeoutException:
            last = "timeout"
    BREAKER["down_until"] = time.time() + BREAKER["cooldown"]
    return {"domain": reg, "unavailable": True,
            "note": f"crt.sh is not answering ({last}). Do not retry; decide with the other evidence."}


def rdap_v2(domain: str) -> dict:
    """v2: keep only the fields the triage uses."""
    out = rdap(domain)
    if not out.get("objectClassName"):
        return out
    events = {e.get("eventAction"): e.get("eventDate") for e in out.get("events", [])}
    registrar = next((e for e in out.get("entities", []) if "registrar" in e.get("roles", [])), {})
    name = next((v[3] for v in (registrar.get("vcardArray") or [None, []])[1] if v and v[0] == "fn"), None)
    return {"domain": out.get("ldhName", "").lower(), "registered": True, "created": events.get("registration"),
            "expires": events.get("expiration"), "registrar": name, "status": out.get("status", [])}


TOOLS = {
    "resolve": {
        "fn": resolve,
        "description": "Resolve a domain over public DNS. Returns status (NOERROR/NXDOMAIN/SERVFAIL/TIMEOUT) and answers.",
        "parameters": {"type": "object", "properties": {
            "domain": {"type": "string"},
            "rtype": {"type": "string", "enum": ["A", "AAAA", "CNAME", "MX", "TXT", "NS"]}},
            "required": ["domain"]},
    },
    "rdap": {
        "fn": rdap,
        "description": "Registration data (RDAP) for the domain's registered name: registrar, creation date, status.",
        "parameters": {"type": "object", "properties": {"domain": {"type": "string"}}, "required": ["domain"]},
    },
    "cert_history": {
        "fn": cert_history,
        "description": "Certificate Transparency history from crt.sh for the registered domain.",
        "parameters": {"type": "object", "properties": {"domain": {"type": "string"}}, "required": ["domain"]},
    },
    "submit_verdict": {
        "fn": None,
        "description": "Finish the triage. Call exactly once when you are confident.",
        "parameters": {"type": "object", "properties": {
            "verdict": {"type": "string", "enum": ["benign", "suspicious", "malicious"]},
            "confidence": {"type": "number", "description": "0 to 1"},
            "reason": {"type": "string"}},
            "required": ["verdict", "confidence", "reason"]},
    },
}


def run_tool(name: str, args: dict, max_chars: int = 20000) -> tuple[str, bool]:
    """Run a tool and return (result_text, ok). The v1 agent caps output at 20k chars."""
    spec = TOOLS.get(name)
    if spec is None or spec["fn"] is None:
        return json.dumps({"error": f"unknown tool {name}"}), False
    try:
        out = spec["fn"](**args)
        return json.dumps(out)[:max_chars], True
    except Exception as e:  # tool errors go back to the model as text
        return json.dumps({"error": f"{type(e).__name__}: {e}"[:500]}), False
