"""Budgets for reading graph chunks, separate from total region size.

The request byte budget counts original chunk bytes, including repeated boundary
edges. It is deliberately conservative; the final engine JSON has its own byte
check after wire-field selection. None of these values is a process RSS bound.
"""
from dataclasses import dataclass
from pathlib import Path


MAX_GRAPH_CHUNK_BYTES = 20_000_000
MAX_GRAPH_CATALOG_BYTES = 20_000_000


class GraphLimitExceeded(ValueError):
    """A complete answer cannot be produced within the selected read budget."""

    code = 'GRAPH_INPUT_LIMIT'


@dataclass(frozen=True)
class GraphReadLimits:
    max_read_bytes: int = 20_000_000
    max_nodes: int = 30_000
    max_edges: int = 50_000

    def __post_init__(self):
        if any(type(value) is not int or value <= 0 for value in
               (self.max_read_bytes, self.max_nodes, self.max_edges)):
            raise ValueError('图读取预算必须为正整数')


ENGINE_GRAPH_LIMITS = GraphReadLimits()
# A chunk must be readable independently, including for offline load_all().
# Keep its policy separate from the total budget of one engine request even
# while both currently use the same engine input constraints.
CHUNK_GRAPH_LIMITS = GraphReadLimits()


def check_read_budget(total: int, limits: GraphReadLimits | None) -> None:
    if limits is not None and total > limits.max_read_bytes:
        raise GraphLimitExceeded(
            f'图块累计读取超限：{total} > {limits.max_read_bytes} 字节；未返回截断路网')


def check_graph_counts(nodes: int, edges: int, limits: GraphReadLimits | None) -> None:
    if limits is not None and (nodes > limits.max_nodes or edges > limits.max_edges):
        raise GraphLimitExceeded(
            f'合并路网超限：{nodes} 节点/{edges} 边，'
            f'上限 {limits.max_nodes}/{limits.max_edges}；未返回截断路网')


def read_bounded(path: Path, max_bytes: int) -> bytes:
    """Read at most limit+1 bytes; a file-size hint never replaces this check."""
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError('文件读取预算必须为非负整数')
    with Path(path).open('rb') as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise GraphLimitExceeded(f'图数据文件超过 {max_bytes} 字节读取上限')
    return raw
