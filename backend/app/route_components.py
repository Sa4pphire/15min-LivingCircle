"""Connectivity for endpoint projection. Only graph node IDs join roads."""


def node_components(edges):
    parent = {}
    size = {}

    def root(node):
        if node not in parent:
            parent[node] = node
            size[node] = 1
        while node != parent[node]:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for edge in edges:
        a, b = root(edge['from']), root(edge['to'])
        if a == b:
            continue
        if size[a] < size[b]:
            a, b = b, a
        parent[b] = a
        size[a] += size[b]
    return {node: root(node) for node in parent}


def edge_component_ordinals(edges):
    """The first edge ordinal names each component, independent of chunk order."""
    by_node = node_components(edges)
    first = {}
    return [first.setdefault(by_node[e['from']], i) for i, e in enumerate(edges)]


def fixed_component_labels(context, candidates):
    index = getattr(context, 'route_node_components', None)
    if index is None:
        index = node_components(context._network['edges'])
    return {edge['id']: index[edge['from']] for edge in candidates}
