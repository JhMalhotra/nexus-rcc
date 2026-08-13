"""
Synthetic historical incident corpus (resolved tickets) that backs the
'incidents' MCP server's search_incidents tool (RAG over past RCAs).
In a real deployment this would be a ServiceNow/Remedy export.
"""

INCIDENT_HISTORY = [
    {
        "id": "HIST-2024-0117",
        "title": "Transport link flap causing cell unavailability on GNB-03 cluster",
        "summary": (
            "Aggregation router uplink experienced repeated LINK-FLAP and "
            "SYNC-LOSS alarms, immediately followed by CELL-UNAVAILABLE across "
            "all sectors on the affected gNB, then downstream GTP-TUNNEL-FAILURE "
            "at the serving UPF. Root cause was a failing SFP transceiver on the "
            "aggregation router uplink port. Fixed by replacing the SFP module."
        ),
        "root_cause_type": "transport_link_failure",
        "resolution": "Replaced faulty SFP transceiver on aggregation router uplink port.",
        "alarm_codes": ["LINK-FLAP", "SYNC-LOSS", "CELL-UNAVAILABLE", "GTP-TUNNEL-FAILURE"],
    },
    {
        "id": "HIST-2024-0203",
        "title": "Power domain failure took down two co-located gNBs",
        "summary": (
            "PWR-DOMAIN-FAIL alarm preceded by a voltage sag alarm on the same "
            "power domain. Two gNBs sharing that power feed went unreachable "
            "within two seconds of each other, along with the aggregation "
            "router on the same feed. Root cause was a rectifier failure at "
            "the site cabinet; site had no battery backup runtime remaining."
        ),
        "root_cause_type": "power_domain_failure",
        "resolution": "Replaced failed rectifier module, verified battery backup capacity.",
        "alarm_codes": ["PWR-VOLTAGE-SAG", "PWR-DOMAIN-FAIL", "GNB-UNREACHABLE", "INTERFACE-DOWN"],
    },
    {
        "id": "HIST-2023-0891",
        "title": "Bad configuration push caused PRACH failures across gNB sectors",
        "summary": (
            "Following a scheduled parameter update window, one gNB began "
            "reporting GNB-CONFIG-MISMATCH followed by PRACH-FAILURE and "
            "CELL-DEGRADED across most of its sectors. No transport or power "
            "alarms were present. Root cause was an incorrect PRACH root "
            "sequence index pushed during the maintenance window."
        ),
        "root_cause_type": "configuration_drift",
        "resolution": "Rolled back the PRACH configuration parameter to the previous known-good value.",
        "alarm_codes": ["GNB-CONFIG-MISMATCH", "PRACH-FAILURE", "CELL-DEGRADED"],
    },
    {
        "id": "HIST-2023-0654",
        "title": "Core SMF session failures cascading to multiple UPFs",
        "summary": (
            "SMF reported SMF-SESSION-FAILURE alarms, quickly followed by "
            "UPF-PACKET-LOSS and GTP-TUNNEL-FAILURE on both associated UPFs, "
            "and finally AMF-SIGNALING-FAILURE. No RAN or transport alarms "
            "were present beforehand. Root cause was a memory leak in the SMF "
            "session manager process under high signaling load, exhausting "
            "session table capacity."
        ),
        "root_cause_type": "core_overload",
        "resolution": "Restarted SMF session manager process; applied vendor patch for the memory leak.",
        "alarm_codes": ["SMF-SESSION-FAILURE", "UPF-PACKET-LOSS", "GTP-TUNNEL-FAILURE", "AMF-SIGNALING-FAILURE"],
    },
    {
        "id": "HIST-2024-0045",
        "title": "Fiber cut mistaken for RAN hardware fault",
        "summary": (
            "Initial triage suspected an RRU hardware fault due to simultaneous "
            "CELL-UNAVAILABLE alarms across a gNB, but the responsible transport "
            "link also showed LINK-FLAP moments earlier. Field dispatch found a "
            "fiber cut from nearby construction work, not a hardware issue."
        ),
        "root_cause_type": "transport_link_failure",
        "resolution": "Spliced fiber; engaged construction contractor for locate-and-mark compliance.",
        "alarm_codes": ["LINK-FLAP", "CELL-UNAVAILABLE", "GNB-UNREACHABLE"],
    },
    {
        "id": "HIST-2024-0299",
        "title": "Site generator transfer failure during grid outage",
        "summary": (
            "Utility grid outage triggered automatic transfer to backup "
            "generator, but the transfer switch failed. PWR-DOMAIN-FAIL "
            "alarm fired for the whole site power domain, taking down the "
            "gNB and aggregation router sharing that feed simultaneously."
        ),
        "root_cause_type": "power_domain_failure",
        "resolution": "Replaced faulty automatic transfer switch; scheduled quarterly generator load tests.",
        "alarm_codes": ["PWR-DOMAIN-FAIL", "GNB-UNREACHABLE", "INTERFACE-DOWN"],
    },
    {
        "id": "HIST-2023-0777",
        "title": "Vendor firmware bug caused BGP flap after software upgrade",
        "summary": (
            "Router firmware upgrade introduced a BGP session flap bug under "
            "specific route-table sizes. Alarms showed BGP-FLAP and "
            "INTERFACE-DOWN on the aggregation router, with downstream "
            "cell unavailability. No power or config-push correlation."
        ),
        "root_cause_type": "transport_link_failure",
        "resolution": "Rolled back router firmware to prior version; opened vendor defect ticket.",
        "alarm_codes": ["BGP-FLAP", "INTERFACE-DOWN", "CELL-UNAVAILABLE"],
    },
    {
        "id": "HIST-2024-0356",
        "title": "Signaling storm from misbehaving IoT device pool overloaded AMF",
        "summary": (
            "A batch of misconfigured IoT devices entered a reconnect loop, "
            "generating N2-INTERFACE-DOWN and AMF-SIGNALING-FAILURE alarms "
            "from excessive registration requests. SMF and UPF alarms followed "
            "as session churn increased. No hardware or transport fault found."
        ),
        "root_cause_type": "core_overload",
        "resolution": "Applied rate-limiting to the affected IoT APN; device fleet firmware patched.",
        "alarm_codes": ["N2-INTERFACE-DOWN", "AMF-SIGNALING-FAILURE", "SMF-SESSION-FAILURE"],
    },
]
