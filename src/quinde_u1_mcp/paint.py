"""Códec de la pintura multicolor de Bambu/Orca (atributo ``paint_color``).

Formato TriangleSelector serializado en hexadecimal y leído desde el final:

* Hoja: nibble ``estado << 2`` (1 → "4", 2 → "8"). Los estados >= 3 se
  escriben como el nibble ``C`` seguido de otro nibble con ``estado - 3``
  (3 → "0C", 4 → "1C").
* Nodo dividido: nibble ``(lado_especial << 2) | num_hijos`` seguido de
  ``num_hijos + 1`` hijos, recursivamente.

El estado coincide con el número de filamento (1-based). 0 = sin pintar.
"""

from __future__ import annotations

from typing import Dict, Tuple, Union

Leaf = Tuple[str, int]
Node = Union[Leaf, Tuple[str, int, int, list]]


def decode(s: str) -> Node:
    nibbles = [int(c, 16) for c in reversed(s)]
    pos = 0

    def nxt() -> int:
        nonlocal pos
        v = nibbles[pos]
        pos += 1
        return v

    def node() -> Node:
        code = nxt()
        num_children = code & 0b11
        if num_children == 0:
            state = code >> 2
            if state == 3:
                state = nxt() + 3
            return ("L", state)
        special = code >> 2
        return ("S", num_children, special, [node() for _ in range(num_children + 1)])

    tree = node()
    if pos != len(nibbles):
        raise ValueError(f"cadena de pintura inválida: {s!r}")
    return tree


def encode(tree: Node) -> str:
    out: list[int] = []

    def node(n: Node) -> None:
        if n[0] == "L":
            state = n[1]
            if state < 3:
                out.append(state << 2)
            else:
                out.append(0b1100)
                out.append(state - 3)
        else:
            _, num_children, special, children = n
            out.append((special << 2) | num_children)
            for c in children:
                node(c)

    node(tree)
    return "".join(f"{v:X}" for v in reversed(out))


def remap(tree: Node, mapping: Dict[int, int]) -> Node:
    if tree[0] == "L":
        return ("L", mapping.get(tree[1], tree[1]))
    return ("S", tree[1], tree[2], [remap(c, mapping) for c in tree[3]])


def count_states(tree: Node, acc: Dict[int, int] | None = None) -> Dict[int, int]:
    acc = {} if acc is None else acc
    if tree[0] == "L":
        acc[tree[1]] = acc.get(tree[1], 0) + 1
    else:
        for c in tree[3]:
            count_states(c, acc)
    return acc


def remap_string(s: str, mapping: Dict[int, int]) -> str:
    """Reasigna los estados de una cadena; lanza error si no hace ida y vuelta."""
    tree = decode(s)
    if encode(tree) != s:
        raise ValueError(f"la cadena no hace ida y vuelta: {s!r}")
    return encode(remap(tree, mapping))
