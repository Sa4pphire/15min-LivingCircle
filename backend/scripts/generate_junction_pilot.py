"""Generate an isolated review bundle; never installs it as an active region."""

import argparse
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.junction_detection import detect_junctions
from app.junction_proposals import build_junction_proposal, apply_junction_proposal
from app.network_audit import audit_network
from app.synthetic_converter import convert_preview_graph


def generate(source, origin):
    candidates = detect_junctions(source, node_ids=source["pilotSelection"]["candidateNodeIds"])
    before = convert_preview_graph(source, origin)
    default, enabled = deepcopy(before), deepcopy(before)
    proposals = []
    for candidate in candidates:
        if candidate["status"] != "ready":
            continue
        proposal = build_junction_proposal(source, default, candidate)
        default, _ = apply_junction_proposal(default, proposal)
        crossings = tuple(c["id"] for c in proposal["annotation"]["connectors"] if c["kind"] == "crossing")
        enabled, _ = apply_junction_proposal(enabled, proposal, selected_crossing_ids=crossings)
        proposals.append(proposal)
    return {"candidates": candidates, "before": before, "default": default,
            "crossings-enabled": enabled, "proposals": proposals}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--selection", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    source = json.loads(args.source.read_text(encoding="utf-8"))
    selection = json.loads(args.selection.read_text(encoding="utf-8"))
    bundle = generate(source, selection["originWgs84"])
    assert bundle == generate(source, selection["originWgs84"]), "non-deterministic pilot generation"
    args.output.mkdir(parents=True, exist_ok=True)
    for name, value in bundle.items():
        (args.output / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {"sourceSha256": hashlib.sha256(args.source.read_bytes()).hexdigest(),
               "deterministicRerun": True, "activeMapChanged": False,
               "candidates": [{k: c.get(k) for k in ("id", "sourceNodeId", "shape", "status", "reason")} for c in bundle["candidates"]],
               "graphs": {key: {"nodes": len(bundle[key]["nodes"]), "edges": len(bundle[key]["edges"]),
                                "edgeKinds": dict(Counter(e["kind"] for e in bundle[key]["edges"])),
                                "audit": audit_network(bundle[key])}
                          for key in ("before", "default", "crossings-enabled")},
               "warning": "Crossings-enabled is a hypothetical geometry review/test variant, not confirmed access."}
    (args.output / "generation-report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"candidates": summary["candidates"], "counts": {k: {x: v[x] for x in ("nodes", "edges", "edgeKinds")} for k, v in summary["graphs"].items()}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
