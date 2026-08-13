"""
Pluggable reasoning layer.

If ANTHROPIC_API_KEY is set in the environment, hypothesis generation and
the final narrative report use the real Claude API. Otherwise, a
transparent heuristic fallback generates the same JSON contract from the
incident signature and catalog of known failure mechanisms, so the whole
pipeline (topology -> evidence -> ranking -> report) is runnable and
demoable with zero external dependencies or cost.

Either way, the LLM (real or heuristic) NEVER decides the final ranking --
it only proposes hypotheses in stage 1. The evidence-scoring engine
(evidence_engine.py) does the ranking deterministically from MCP tool
results, per the architecture principle: LLM proposes, evidence disposes.
"""
from __future__ import annotations
import os
import json

MECHANISM_CATALOG = [
    {
        "id": "transport_link_failure",
        "label": "Transport link failure",
        "mechanism": (
            "A transport link (fiber/microwave/aggregation uplink) between the "
            "router and gNB degrades or flaps, cutting off backhaul for the "
            "cells behind it and producing downstream GTP tunnel failures at "
            "the serving UPF."
        ),
        "signature_alarm_codes": ["LINK-FLAP", "SYNC-LOSS", "BGP-FLAP", "INTERFACE-DOWN"],
    },
    {
        "id": "power_domain_failure",
        "label": "Power domain failure",
        "mechanism": (
            "A shared power feed (rectifier, transfer switch, battery backup) "
            "fails, taking down every element on that power domain "
            "simultaneously and completely (hard outage, not degradation)."
        ),
        "signature_alarm_codes": ["PWR-VOLTAGE-SAG", "PWR-DOMAIN-FAIL"],
    },
    {
        "id": "configuration_drift",
        "label": "RAN configuration error / drift",
        "mechanism": (
            "A bad parameter push (often during a maintenance window) causes "
            "a gNB to reject random-access attempts or mismatch config, "
            "degrading cells without any transport or power symptom."
        ),
        "signature_alarm_codes": ["GNB-CONFIG-MISMATCH", "PRACH-FAILURE", "CELL-DEGRADED"],
    },
    {
        "id": "core_overload",
        "label": "Core network function overload",
        "mechanism": (
            "A core network function (SMF/AMF/UPF) becomes overloaded or "
            "leaks resources under signaling load, causing session failures "
            "that cascade to every UPF/gNB it serves -- without any single "
            "RAN or transport element being the true origin."
        ),
        "signature_alarm_codes": ["SMF-SESSION-FAILURE", "AMF-SIGNALING-FAILURE", "N2-INTERFACE-DOWN"],
    },
]


def _heuristic_generate_hypotheses(incident_signature: dict) -> list[dict]:
    """
    Deterministic stand-in for an LLM call: scores each known mechanism by
    alarm-code overlap with the incident signature and returns all
    mechanisms with any plausibility, worst last. This mirrors what an LLM
    prompted with the mechanism catalog + alarm codes would produce, without
    requiring API access.
    """
    observed_codes = {a["code"] for a in incident_signature.get("alarms_sample", [])}
    scored = []
    for mech in MECHANISM_CATALOG:
        overlap = len(observed_codes & set(mech["signature_alarm_codes"]))
        scored.append((overlap, mech))
    scored.sort(key=lambda x: -x[0])

    hypotheses = []
    for i, (overlap, mech) in enumerate(scored):
        hypotheses.append({
            "id": f"H{i+1}",
            "text": mech["label"],
            "mechanism_id": mech["id"],
            "mechanism": mech["mechanism"],
            "prior_alarm_overlap": overlap,
        })
    return hypotheses


def _anthropic_generate_hypotheses(incident_signature: dict) -> list[dict]:
    import anthropic
    client = anthropic.Anthropic()
    catalog_desc = "\n".join(f"- {m['id']}: {m['label']} -- {m['mechanism']}" for m in MECHANISM_CATALOG)
    prompt = f"""You are a telecom NOC RCA assistant. Given this pre-correlated
incident signature (already deduplicated and topology-clustered from a raw
alarm stream -- you are NOT seeing raw alarm floods), propose which of the
following known failure mechanisms could plausibly explain it. You may
propose more than one as competing hypotheses; do not assume any single one
is correct, evidence gathering happens in a later stage.

Known mechanisms:
{catalog_desc}

Incident signature:
{json.dumps(incident_signature, indent=2)}

Return ONLY a JSON array, no other text, of objects:
[{{"id": "H1", "text": "<label>", "mechanism_id": "<id from catalog>", "mechanism": "<short reasoning why this could fit>"}}]
Order from most to least plausible given the alarm codes present."""

    resp = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=1000,
        messages=[{"role": "user", "content": prompt}],
    )
    text = resp.content[0].text.strip()
    text = text.replace("```json", "").replace("```", "").strip()
    return json.loads(text)


def generate_hypotheses(incident_signature: dict) -> list[dict]:
    if os.environ.get("ANTHROPIC_API_KEY"):
        try:
            return _anthropic_generate_hypotheses(incident_signature)
        except Exception as e:
            print(f"[llm_interface] Anthropic call failed ({e}), falling back to heuristic.")
    return _heuristic_generate_hypotheses(incident_signature)


def narrate_report(incident_signature: dict, ranked_hypotheses: list[dict],
                    remediation: str) -> str:
    """Generate the human-readable incident report. Same fallback pattern."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        try:
            import anthropic
            client = anthropic.Anthropic()
            prompt = f"""Write a concise NOC incident report (under 200 words) from this
data. Be factual, cite the evidence scores, do not invent details.

Incident signature: {json.dumps(incident_signature, indent=2)}
Ranked hypotheses with evidence: {json.dumps(ranked_hypotheses, indent=2)}
Remediation taken/recommended: {remediation}
"""
            resp = client.messages.create(
                model="claude-sonnet-4-6", max_tokens=500,
                messages=[{"role": "user", "content": prompt}],
            )
            return resp.content[0].text.strip()
        except Exception as e:
            print(f"[llm_interface] Anthropic narrate call failed ({e}), falling back to template.")

    top = ranked_hypotheses[0] if ranked_hypotheses else None
    lines = [f"Incident {incident_signature.get('incident_id')} — automated RCA report", ""]
    if top:
        lines.append(
            f"Most likely root cause: {top['text']} "
            f"(evidence score {top['evidence_score']}, contradiction score {top['contradiction_score']})."
        )
        lines.append(f"Mechanism: {top.get('mechanism', 'n/a')}")
    lines.append(f"Affected layers: {', '.join(incident_signature.get('affected_layers', []))}")
    lines.append(f"Alarm count in signature: {incident_signature.get('alarm_count')}")
    lines.append(f"Recommended remediation: {remediation}")
    return "\n".join(lines)
