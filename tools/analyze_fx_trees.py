"""Estimate local common subexpressions in a NineSync FX node atlas ZIP.

Each group definition counts once per conversion, as in the atlas README.
The export lacks driver bindings and full precision Blender state. Matching
serialized nodes are candidates for testing in Blender, never proof of parity.
"""

import argparse
import json
import zipfile
from collections import Counter, defaultdict
from graphlib import TopologicalSorter
from pathlib import Path


PURE = {
    "ShaderNodeMath", "ShaderNodeVectorMath", "ShaderNodeSeparateXYZ", "ShaderNodeCombineXYZ",
    "ShaderNodeSeparateColor", "ShaderNodeCombineColor", "FunctionNodeSeparateColor",
    "FunctionNodeCombineColor", "FunctionNodeBooleanMath", "FunctionNodeIntegerMath",
    "FunctionNodeMatrixMultiply", "FunctionNodeCombineMatrix", "FunctionNodeSeparateMatrix",
}


def analyze_group(group, aliases=False):
    nodes = {n["id"]: n for n in group["nodes"]}
    incoming = defaultdict(list)
    outgoing = defaultdict(set)
    for src, _, output, dst, _, socket in group["links"]:
        outgoing[src].add(output)
        incoming[dst].append((socket, src, output))

    # Stop at all other nodes, including group instances and zone boundaries.
    allowed = PURE | {"NodeReroute", "NodeGroupInput"} if aliases else PURE
    active = {i for i, n in nodes.items() if n["type"] in allowed and n["mute"] == "False"}
    order = TopologicalSorter({
        i: [src for _, src, _ in incoming[i] if src in active] for i in sorted(active)
    })
    representatives = {}
    expressions = {}
    counts = Counter(nodes=len(nodes), links=len(group["links"]))
    group_inputs = [i for i, n in nodes.items() if n["type"] == "NodeGroupInput" and n["mute"] == "False"]
    counts["extra_inputs"] = max(len(group_inputs) - 1, 0)
    for i in order.static_order():
        node = nodes[i]
        kind = node["type"]
        inputs = sorted((socket, *representatives.get((src, output), (src, output)))
                        for socket, src, output in incoming[i])
        if kind == "NodeGroupInput":
            # All group input nodes expose the same interface identifiers.
            for output in outgoing[i]:
                representatives[i, output] = (group_inputs[0], output)
            continue
        if kind == "NodeReroute":
            if len(inputs) == 1:
                for output in outgoing[i]:
                    representatives[i, output] = inputs[0][1:]
            continue
        counts["eligible"] += 1
        props = {k: v for k, v in node.items() if k not in {"id", "name", "label", "parent"}}
        key = (json.dumps(props, sort_keys=True), tuple(inputs))
        canonical = expressions.setdefault(key, i)
        if i != canonical:
            counts["duplicates"] += 1
            if not inputs:
                counts["unlinked"] += 1
            counts[kind] += 1
            for output in outgoing[i]:
                representatives[i, output] = (canonical, output)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, nargs="?", default=Path(".local/FX-Node-Trees.zip"))
    parser.add_argument("--aliases", action="store_true", help="also trace reroutes and equivalent group inputs")
    parser.add_argument("--top", type=int, default=10, help="number of groups to list")
    args = parser.parse_args()
    totals = defaultdict(Counter)
    ranked = []
    sources = generated = conversions = 0
    with zipfile.ZipFile(args.archive) as atlas:
        for name in atlas.namelist():
            if not (name.startswith("graphs/") and name.endswith(".json")):
                continue
            sources += 1
            results = json.loads(atlas.read(name))["results"]
            generated += any(r.get("groups") for r in results.values())
            for mode, result in results.items():
                groups = result.get("groups", [])
                conversions += bool(groups)
                for group in groups:
                    counts = analyze_group(group, args.aliases)
                    for bucket in ("total", mode, group["type"]):
                        totals[bucket].update(counts)
                    if counts["duplicates"]:
                        ranked.append((counts["duplicates"], counts["nodes"], name, mode, group["id"], group["name"]))
    print(f"{sources} sources, {generated} generated, {conversions} conversions, {len(ranked)} groups with matches")
    for bucket, c in totals.items():
        print(f"{bucket:20} {c['nodes']:6} nodes {c['links']:7} links {c['eligible']:6} eligible "
              f"{c['duplicates']:5} candidates ({c['unlinked']} without input links) "
              f"{c['extra_inputs']:5} extra group inputs")
    print({k: n for k, n in totals["total"].most_common() if k in PURE})
    for duplicates, size, *details in sorted(ranked, reverse=True)[:args.top]:
        print(f"{duplicates:5}/{size:<5}", *details)


if __name__ == "__main__":
    main()
