from collections import defaultdict
from functools import lru_cache
import math
from statistics import median

import numpy as np


# Removes every node that does not lead to the output; shaders often compute values they never use, which
# would otherwise bloat the tree.
def mme_prune_tree(tree, output=None):
    if output is None:
        output = next((n for n in tree.nodes if n.bl_idname in ("ShaderNodeOutputMaterial", "NodeGroupOutput")), None)
    if output is None:
        return
    keep = upstream_names(tree, output)
    for node in [n for n in tree.nodes if n.name not in keep and n.bl_idname != "NodeFrame"]:
        tree.nodes.remove(node)


def upstream_names(tree, output):
    upstream = {}
    for link in tree.links:
        upstream.setdefault(link.to_node.name, set()).add(link.from_node.name)
    keep = set()
    stack = [output.name]
    while stack:
        name = stack.pop()
        if name in keep:
            continue
        keep.add(name)
        stack.extend(upstream.get(name, ()))
    return keep


MME_NODE_HEIGHTS = {
    "ShaderNodeMath": 150.0,
    "FunctionNodeIntegerMath": 150.0,
    "FunctionNodeBooleanMath": 130.0,
    "FunctionNodeBitMath": 150.0,
    "GeometryNodeSwitch": 150.0,
    "ShaderNodeValue": 90.0,
    "ShaderNodeCombineXYZ": 130.0,
    "ShaderNodeSeparateXYZ": 130.0,
    "ShaderNodeSeparateColor": 150.0,
    "ShaderNodeValToRGB": 170.0,
    "FunctionNodeSeparateColor": 150.0,
    "ShaderNodeTexImage": 280.0,
    "GeometryNodeImageTexture": 260.0,
    "NodeGroupInput": 70.0,
}


# Estimated node size for layout, since real sizes are not known before the tree is drawn.
def mme_node_size(node):
    height = MME_NODE_HEIGHTS.get(node.bl_idname)
    if height is None:
        rows = sum(1 for s in node.inputs if s.enabled and not s.hide)
        rows += sum(1 for s in node.outputs if s.enabled and not s.hide)
        height = 36.0 + 22.0 * rows
    return max(node.width, 140.0), height


def mme_layout_ports(node):
    outputs = [s for s in node.outputs if s.enabled and not s.hide and not s.is_unavailable]
    inputs = [s for s in node.inputs if s.enabled and not s.hide and not s.is_unavailable]
    if node.hide:
        ports = {socket: 16 + 10 * i for sockets in (outputs, inputs)
                 for i, socket in enumerate(sockets)}
        return max(36, 20 + 10 * max(len(inputs), len(outputs))), ports
    ports = {socket: 38 + 22 * i for i, socket in enumerate(outputs)}
    offset = 44 + 22 * len(outputs)
    offset += {"TEX_IMAGE": 125, "TEX_COORD": 24, "VECT_MATH": 26, "MATH": 26,
               "MIX": 60, "ATTRIBUTE": 52}.get(node.type, 0)
    for socket in inputs:
        ports[socket] = offset
        if socket.type == "VECTOR" and not socket.is_linked and not socket.hide_value:
            offset += 72
        else:
            offset += 22
    return max(mme_node_size(node)[1], offset + 14), ports


def mme_wire_score(positions, widths, heights, edges):
    """Estimate crossings and node intersections from straight socket chords."""
    backwards = obstructed = crossed = distance = 0
    segments = []
    for source, target, start, end in edges:
        x, y = positions[source]
        right, top = positions[target]
        x += widths[source]
        if right <= x:
            backwards += 1
            continue
        y += start
        finish = top + end
        slope = (finish - y) / (right - x)
        distance += right - x + abs(finish - y)
        for node, (left, top) in enumerate(positions):
            if node in (source, target):
                continue
            begin, stop = max(left, x), min(left + widths[node], right)
            if begin >= stop:
                continue
            a, b = y + slope * (begin - x), y + slope * (stop - x)
            obstructed += min(a, b) < top + heights[node] and max(a, b) > top
        for left, stop, top, gradient in segments:
            lo, hi = max(x, left), min(right, stop)
            if hi <= lo:
                continue
            d1 = y + slope * (lo - x) - top - gradient * (lo - left)
            d2 = y + slope * (hi - x) - top - gradient * (hi - left)
            crossed += d1 * d2 < -.01
        segments.append((x, right, y, slope))
    return backwards, obstructed, crossed, distance


def _pack_column(column, wishes, heights, ys):
    # Fit conflicting desired positions together while giving every node room.
    blocks = []
    offset = 0
    for i in column:
        blocks.append(([i], wishes[i] - offset))
        offset += heights[i] + 34
        while len(blocks) > 1 and blocks[-2][1] > blocks[-1][1]:
            right, b = blocks.pop()
            left, a = blocks.pop()
            members = left + right
            blocks.append((members, (len(left) * a + len(right) * b) / len(members)))
    offset = 0
    for members, center in blocks:
        for i in members:
            ys[i] = center + offset
            offset += heights[i] + 34


def _vertical_wire_scorer(positions, widths, heights, edges):
    """Cache horizontal intersections while comparing candidates in fixed columns."""
    x = np.asarray(positions, dtype=np.float64)[:, 0]
    source, target, start, end = np.asarray(edges, dtype=np.float64).reshape(-1, 4).T
    source, target = source.astype(np.intp), target.astype(np.intp)
    left = x[source] + np.asarray(widths)[source]
    right = x[target]
    forward = left < right
    backwards = int(np.count_nonzero(~forward))
    source, target, start, end, left, right = (
        values[forward] for values in (source, target, start, end, left, right)
    )

    low = np.maximum(left[:, None], left)
    high = np.minimum(right[:, None], right)
    a, b = np.nonzero(np.tril(low < high, k=-1))
    cross_start, cross_end = low[a, b], high[a, b]
    low = np.maximum(left[:, None], x)
    high = np.minimum(right[:, None], x + widths)
    nodes = np.arange(len(x))
    wire, box = np.nonzero((low < high) & (source[:, None] != nodes) & (target[:, None] != nodes))
    box_start, box_end = low[wire, box], high[wire, box]
    box_height = np.asarray(heights)[box]
    span = right - left

    def score(candidate):
        y = np.asarray(candidate, dtype=np.float64)[:, 1]
        base = y[source] + start
        delta = (y[target] + end) - base
        slope = delta / span

        def ordinate(i, at):
            return base[i] + slope[i] * (at - left[i])

        # Keep the same subtraction order as mme_wire_score near coincident wires.
        first = ordinate(a, cross_start) - base[b] - slope[b] * (cross_start - left[b])
        last = ordinate(a, cross_end) - base[b] - slope[b] * (cross_end - left[b])
        crossings = int(np.count_nonzero(first * last < -.01))
        first, last = ordinate(wire, box_start), ordinate(wire, box_end)
        obstructions = int(np.count_nonzero((np.minimum(first, last) < y[box] + box_height)
                                            & (np.maximum(first, last) > y[box])))
        distance = float(np.sum(span + np.abs(delta)))
        return backwards, obstructions, crossings, distance

    return score


def _refine_columns(positions, columns, heights, wire_score):
    def score(candidate):
        backwards, obstructions, crossings, length = wire_score(candidate)
        return backwards, crossings + obstructions, crossings, length

    best = score(positions)
    for _ in range(2):
        for column in columns:
            order = sorted(column, key=lambda i: positions[i][1])
            for index in range(len(order) - 1):
                a, b = order[index:index + 2]
                x, top = positions[a]
                _, bottom = positions[b]
                if top > bottom:
                    continue
                candidate = positions.copy()
                candidate[b] = (x, top)
                candidate[a] = (x, bottom + heights[b] - heights[a])
                quality = score(candidate)
                if quality < best:
                    positions, best = candidate, quality
                    # The next swap must still be between adjacent nodes.
                    order[index], order[index + 1] = b, a
    return positions


def _align_column_ports(positions, columns, heights, wire_score, neighbors, minimum=None):
    def score(candidate):
        backwards, obstructions, crossings, length = wire_score(candidate)
        return backwards, crossings + obstructions, crossings, length

    best = score(positions)
    for _ in range(2):
        for column in columns:
            order = sorted(column, key=lambda i: positions[i][1])
            for index, node in enumerate(order):
                x, y = positions[node]
                previous = order[index - 1] if index else None
                following = order[index + 1] if index + 1 < len(order) else None
                lo = positions[previous][1] + heights[previous] + 34 if previous is not None else y - 320
                if minimum is not None:
                    lo = max(lo, minimum)
                hi = positions[following][1] - heights[node] - 34 if following is not None else y + 320
                wishes = [positions[other][1] + offset for other, offset in neighbors[node]]
                if lo > hi or not wishes:
                    continue
                candidates = sorted({max(lo, min(hi, value)) for value in (*wishes, median(wishes), lo, hi)})
                for target in candidates:
                    candidate = positions.copy()
                    candidate[node] = x, target
                    quality = score(candidate)
                    if quality < best:
                        positions, best = candidate, quality
    return positions


def mme_compact_layout(tree, block_of, labels, *, refine_columns=False, align_ports=False,
                       parallel=None):
    """Lay out new definitions with local input columns and socket-aware ordering."""
    nodes = list(tree.nodes)
    if not nodes:
        return
    for node in nodes:
        block = block_of.get(node.name)
        if not node.label and isinstance(block, int) and node.type != "GROUP_INPUT":
            node.label = labels[block]
        node.select = False
        node.width = max(155, node.width, min(305, 40 + 6 * len(node.label)))
        for socket in node.outputs:
            if not socket.is_linked and any(s.is_linked for s in node.outputs):
                socket.hide = True
    tree.nodes.active = None
    ids = {node: i for i, node in enumerate(nodes)}
    heights, ports = zip(*(mme_layout_ports(node) for node in nodes))
    widths = [node.width for node in nodes]
    edges = [(ids[l.from_node], ids[l.to_node], ports[ids[l.from_node]].get(l.from_socket, 38),
              ports[ids[l.to_node]].get(l.to_socket, 38)) for l in tree.links]
    pair = tuple(ids[n] for n in parallel) if parallel else None
    best = _compact_positions(tuple(widths), tuple(heights), tuple(edges), refine_columns, align_ports, pair)
    if best is None:
        mme_layout(tree, block_of, labels)
        return
    for node, (x, y) in zip(nodes, best):
        node.location = x, -y


@lru_cache(maxsize=32)
def _compact_positions(widths, heights, edges, refine_columns, align_ports, pair=None):
    """Cache only numeric geometry. No Blender IDs or socket references survive."""
    count = len(widths)
    before, after = defaultdict(list), defaultdict(list)
    pending = [0] * count
    for a, b, start, end in edges:
        before[b].append((a, start - end))
        after[a].append((b, end - start))
        pending[a] += 1
    ready = [i for i, remaining in enumerate(pending) if remaining == 0]
    depth = [0] * count
    for i in ready:
        for upstream, _ in before[i]:
            depth[upstream] = max(depth[upstream], depth[i] + 1)
            pending[upstream] -= 1
            if not pending[upstream]:
                ready.append(upstream)
    if len(ready) != count:
        return None
    layers = defaultdict(list)
    for i, column in enumerate(depth):
        layers[column].append(i)
    columns = [layers[column] for column in sorted(layers, reverse=True)]
    xs, ys = [0] * count, [0] * count
    x = 0
    for column in columns:
        top = 0
        for i in column:
            xs[i], ys[i] = x, top
            top += heights[i] + 34
        x += max(widths[i] for i in column) + 88
    best = list(zip(xs, ys))
    wire_score = _vertical_wire_scorer(best, widths, heights, edges) if len(edges) <= 650 else None
    best_score = None
    for sweep in range(8):
        forward = sweep % 2 == 0
        neighbors = before if forward else after
        for column in columns if forward else reversed(columns):
            wishes = {i: median([ys[j] + offset for j, offset in neighbors[i]] or [ys[i]]) for i in column}
            column.sort(key=lambda i: (wishes[i], ys[i], i))
            _pack_column(column, wishes, heights, ys)
        candidate = list(zip(xs, ys))
        if wire_score is None:
            best = candidate
        else:
            backward, obstruction, crossing, length = wire_score(candidate)
            score = backward, crossing + obstruction, obstruction, length
            if best_score is None or score < best_score:
                best, best_score = candidate, score
    if pair:
        # Reserve parallel channels between the two nodes above the other columns.
        source, sink = pair
        fixed = {source, sink, *(i for i, _ in after[sink])}
        top = min((y for i, (_, y) in enumerate(best) if i not in fixed), default=0)
        best = [(x + (165 if x >= xs[sink] else 0),
                 -heights[source] - (22 if i == source else 66) if i in fixed else y - top)
                for i, (x, y) in enumerate(best)]
        columns = [[i for i in col if i not in fixed] for col in columns]
        if len(edges) <= 450:
            wire_score = _vertical_wire_scorer(best, widths, heights, edges)
    if refine_columns and len(edges) <= 450:
        best = _refine_columns(best, columns, heights, wire_score)
    if align_ports and len(edges) <= 450:
        neighbors = [before[node] + after[node] for node in range(count)]
        best = _align_column_ports(best, columns, heights, wire_score, neighbors, 0 if pair else None)
    return tuple(best)


# Places nodes without overlaps. Nodes created for the same HLSL statement form a block; blocks are ordered
# left to right by what feeds what,
# and inside a block nodes are layered by depth. Multi-node blocks get a labelled frame.
def mme_layout(tree, block_of, labels):
    nodes = [n for n in tree.nodes if n.bl_idname != "NodeFrame"]
    if not nodes:
        return
    names = {n.name: n for n in nodes}
    feeds = {n.name: set() for n in nodes}
    for link in tree.links:
        if link.from_node.name in names and link.to_node.name in names:
            feeds[link.to_node.name].add(link.from_node.name)
    group_of = {}
    for node in nodes:
        block = block_of.get(node.name)
        group_of[node.name] = "pre" if block is None else block
    block_feeds = {}
    for name, sources in feeds.items():
        mine = group_of[name]
        block_feeds.setdefault(mine, set())
        for source in sources:
            if group_of[source] != mine:
                block_feeds[mine].add(group_of[source])
    level = {}

    def block_level(block, trail=()):
        if block in level:
            return level[block]
        if block in trail:
            return 0
        found = 0
        for source in block_feeds.get(block, ()):
            found = max(found, block_level(source, trail + (block,)) + 1)
        level[block] = found
        return found

    for block in block_feeds:
        block_level(block)
    if "out" in level:
        level["out"] = max(level.values()) + (0 if len(level) == 1 else 1)
    local = {}

    def local_depth(name, trail=()):
        if name in local:
            return local[name]
        found = 0
        for source in feeds[name]:
            if group_of[source] == group_of[name] and source not in trail:
                found = max(found, local_depth(source, trail + (name,)) + 1)
        local[name] = found
        return found

    members = {}
    for node in nodes:
        local_depth(node.name)
        members.setdefault(group_of[node.name], []).append(node)
    sizes = {n.name: mme_node_size(n) for n in nodes}
    shapes = {}
    for block, block_nodes in members.items():
        columns = {}
        for node in block_nodes:
            columns.setdefault(local[node.name], []).append(node)
        widths = []
        heights = []
        for depth in sorted(columns):
            widths.append(max(sizes[n.name][0] for n in columns[depth]))
            heights.append(sum(sizes[n.name][1] + MME_NODE_GAP_Y for n in columns[depth]))
        shapes[block] = (columns, widths, sum(widths) + MME_NODE_GAP_X * (len(widths) - 1), max(heights))
    by_level = {}
    for block in members:
        by_level.setdefault(level.get(block, 0), []).append(block)

    def order(block):
        if block == "pre":
            return -1
        if block == "out":
            return 1 << 30
        return block

    x = 0.0
    frames = []
    where = {}
    for lvl in sorted(by_level):
        blocks = sorted(by_level[lvl], key=order)
        column_width = max(shapes[b][2] for b in blocks)
        y = 0.0
        for block in blocks:
            columns, widths, width, height = shapes[block]
            label = labels[block] if isinstance(block, int) and block < len(labels) else None
            framed = label is not None and len(members[block]) > 1
            top = y - (40.0 if framed else 0.0)
            cx = x
            for depth, column_w in zip(sorted(columns), widths):
                cy = top
                for node in columns[depth]:
                    where[node.name] = (cx, cy)
                    cy -= sizes[node.name][1] + MME_NODE_GAP_Y
                cx += column_w + MME_NODE_GAP_X
            if framed:
                frames.append((label, members[block]))
            elif label is not None and members[block] and not members[block][0].label and members[block][0].bl_idname != "NodeGroupInput":
                members[block][0].label = label
            y = top - height - MME_BLOCK_GAP_Y
        x += column_width + MME_BLOCK_GAP_X
    for label, block_nodes in frames:
        frame = tree.nodes.new("NodeFrame")
        frame.label = label
        frame.label_size = 14
        frame.shrink = True
        for node in block_nodes:
            node.parent = frame
    flat = []
    for node in tree.nodes:
        flat.extend(where.get(node.name, (0.0, 0.0)))
    tree.nodes.foreach_set("location", flat)


def mme_consolidate_inputs(tree):
    """Merge nearby Group Input copies within a generated frame."""
    by_parent = {}
    for node in tree.nodes:
        if node.bl_idname == "NodeGroupInput":
            by_parent.setdefault(node.parent, []).append(node)
    links_by_node = {}
    for link in tree.links:
        if link.from_node.bl_idname == "NodeGroupInput":
            links_by_node.setdefault(link.from_node, []).append(link)

    def edge_distance(source, target):
        x, y = source.location_absolute
        tx, ty = target.location_absolute
        return math.hypot(x + source.width - tx, y - ty)

    moved = {}
    for nodes in by_parent.values():
        kept = []
        for node in nodes:
            links = links_by_node.get(node, ())
            if any(link.to_socket.is_multi_input for link in links):
                kept.append(node)
                continue
            old_lengths = [edge_distance(node, link.to_node) for link in links]
            best, best_growth = None, float("inf")
            for candidate in kept:
                growth = [edge_distance(candidate, link.to_node) - length
                          for link, length in zip(links, old_lengths)]
                total = sum(growth)
                if max(growth, default=0.0) <= 150.0 and total <= 50.0 and total < best_growth:
                    best, best_growth = candidate, total
            if best is None:
                kept.append(node)
                continue
            outputs = {socket.identifier: socket for socket in best.outputs}
            for link in links:
                output = outputs[link.from_socket.identifier]
                tree.links.new(output, link.to_socket)
                output.hide = False
            moved[node.name] = best
            tree.nodes.remove(node)
    return moved


MME_NODE_GAP_X = 40.0


MME_NODE_GAP_Y = 16.0


MME_BLOCK_GAP_X = 120.0


MME_BLOCK_GAP_Y = 70.0
