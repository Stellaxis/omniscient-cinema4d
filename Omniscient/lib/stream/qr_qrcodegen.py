"""
Dependency-free QR code generator for Omniscient pairing QR payloads.

Targets a single robust configuration:
- QR Version: 6
- Error correction: L
- Byte mode UTF-8
"""

from __future__ import annotations

from typing import List

MAX_PAYLOAD_BYTES_V6_L = 134


class QRMatrix:
    __slots__ = ("size", "modules")

    def __init__(self, size: int, modules: List[List[bool]]):
        self.size = size
        self.modules = modules

    def get(self, x: int, y: int) -> bool:
        return self.modules[y][x]


def make_qr_matrix(text: str) -> QRMatrix:
    data = text.encode("utf-8")
    if len(data) > MAX_PAYLOAD_BYTES_V6_L:
        raise ValueError("Pairing URL too long for QR v6-L: {0} bytes".format(len(data)))

    version = 6
    ecl_format_bits = 0b01  # L
    size = version * 4 + 17  # 41

    num_blocks = 2
    data_cw_total = 136
    ecc_cw_per_block = 18

    data_codewords = _make_data_codewords(data, data_cw_total)
    all_codewords = _add_ecc_and_interleave(data_codewords, num_blocks, ecc_cw_per_block)

    modules = [[False] * size for _ in range(size)]
    is_function = [[False] * size for _ in range(size)]

    def set_func(x: int, y: int, v: bool):
        modules[y][x] = v
        is_function[y][x] = True

    def set_data(x: int, y: int, v: bool):
        modules[y][x] = v

    _draw_function_patterns(version, modules, is_function, set_func)
    _draw_codewords(version, modules, is_function, all_codewords, set_data)

    best_penalty = 1 << 60
    best_modules = None
    for mask in range(8):
        trial = [row[:] for row in modules]
        _apply_mask(trial, is_function, mask)
        _draw_format_bits(trial, is_function, ecl_format_bits, mask)
        penalty = _penalty_score(trial)
        if penalty < best_penalty:
            best_penalty = penalty
            best_modules = trial

    if best_modules is None:
        raise RuntimeError("Failed to generate QR matrix")
    return QRMatrix(size=size, modules=best_modules)


def _make_data_codewords(payload: bytes, total_data_codewords: int) -> List[int]:
    bits: List[int] = []

    def push(val: int, width: int):
        for i in range(width - 1, -1, -1):
            bits.append((val >> i) & 1)

    push(0b0100, 4)  # byte mode
    push(len(payload), 8)
    for byte in payload:
        push(byte, 8)

    push(0, 4)  # terminator
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords: List[int] = []
    for i in range(0, len(bits), 8):
        value = 0
        for j in range(8):
            value = (value << 1) | bits[i + j]
        codewords.append(value)

    pads = [0xEC, 0x11]
    i = 0
    while len(codewords) < total_data_codewords:
        codewords.append(pads[i & 1])
        i += 1
    return codewords[:total_data_codewords]


def _add_ecc_and_interleave(data: List[int], num_blocks: int, ecc_len: int) -> List[int]:
    if len(data) % num_blocks != 0:
        raise ValueError("Unexpected block split")

    block_data_len = len(data) // num_blocks
    generator = _rs_generator_poly(ecc_len)
    blocks: List[List[int]] = []
    offset = 0
    for _ in range(num_blocks):
        block = data[offset:offset + block_data_len]
        offset += block_data_len
        ecc = _rs_remainder(block, generator)
        blocks.append(block + ecc)

    out: List[int] = []
    max_len = max(len(block) for block in blocks)
    for i in range(max_len):
        for block in blocks:
            if i < len(block):
                out.append(block[i])
    return out


def _draw_function_patterns(version: int, modules, is_function, set_func):
    size = version * 4 + 17

    def draw_finder(cx: int, cy: int):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x = cx + dx
                y = cy + dy
                if 0 <= x < size and 0 <= y < size:
                    dist = max(abs(dx), abs(dy))
                    set_func(x, y, dist != 2 and dist != 4)

    draw_finder(3, 3)
    draw_finder(size - 4, 3)
    draw_finder(3, size - 4)

    for i in range(8):
        set_func(7, i, False)
        set_func(i, 7, False)
        set_func(size - 8, i, False)
        set_func(size - 1 - i, 7, False)
        set_func(7, size - 1 - i, False)
        set_func(i, size - 8, False)

    for i in range(8, size - 8):
        set_func(i, 6, (i % 2) == 0)
        set_func(6, i, (i % 2) == 0)

    positions = [6, 34]

    def draw_alignment(cx: int, cy: int):
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                set_func(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)

    for y in positions:
        for x in positions:
            if (x == 6 and y == 6) or (x == 6 and y == size - 7) or (x == size - 7 and y == 6):
                continue
            draw_alignment(x, y)

    set_func(8, size - 8, True)

    for i in range(9):
        is_function[8][i] = True
        is_function[i][8] = True
    for i in range(8):
        is_function[8][size - 1 - i] = True
    for i in range(7):
        is_function[size - 1 - i][8] = True
    is_function[size - 8][8] = True


def _draw_codewords(version: int, modules, is_function, codewords: List[int], set_data):
    size = version * 4 + 17
    bit_index = 0
    total_bits = len(codewords) * 8

    def get_bit(i: int) -> bool:
        if i >= total_bits:
            return False
        byte = codewords[i >> 3]
        return ((byte >> (7 - (i & 7))) & 1) != 0

    right = size - 1
    while right > 0:
        if right == 6:
            right -= 1
        for vert in range(size):
            y = size - 1 - vert if (((right + 1) // 2) % 2 == 0) else vert
            for dx in range(2):
                x = right - dx
                if not is_function[y][x]:
                    set_data(x, y, get_bit(bit_index))
                    bit_index += 1
        right -= 2


def _mask_bit(mask: int, x: int, y: int) -> bool:
    if mask == 0:
        return (x + y) % 2 == 0
    if mask == 1:
        return y % 2 == 0
    if mask == 2:
        return x % 3 == 0
    if mask == 3:
        return (x + y) % 3 == 0
    if mask == 4:
        return (x // 3 + y // 2) % 2 == 0
    if mask == 5:
        return (x * y) % 2 + (x * y) % 3 == 0
    if mask == 6:
        return ((x * y) % 2 + (x * y) % 3) % 2 == 0
    return ((x + y) % 2 + (x * y) % 3) % 2 == 0


def _apply_mask(modules, is_function, mask: int):
    size = len(modules)
    for y in range(size):
        for x in range(size):
            if is_function[y][x]:
                continue
            if _mask_bit(mask, x, y):
                modules[y][x] = not modules[y][x]


def _draw_format_bits(modules, is_function, ecl_bits: int, mask: int):
    size = len(modules)
    data = (ecl_bits << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ (0x537 if (rem & (1 << 9)) else 0)
    bits = ((data << 10) | rem) ^ 0x5412

    def set_fmt(x: int, y: int, value: int):
        modules[y][x] = value != 0
        is_function[y][x] = True

    for i in range(0, 6):
        set_fmt(8, i, (bits >> i) & 1)
    set_fmt(8, 7, (bits >> 6) & 1)
    set_fmt(8, 8, (bits >> 7) & 1)
    set_fmt(7, 8, (bits >> 8) & 1)
    for i in range(9, 15):
        set_fmt(14 - i, 8, (bits >> i) & 1)

    for i in range(0, 8):
        set_fmt(size - 1 - i, 8, (bits >> i) & 1)
    for i in range(8, 15):
        set_fmt(8, size - 15 + i, (bits >> i) & 1)


def _penalty_score(modules) -> int:
    size = len(modules)
    penalty = 0

    for y in range(size):
        run_color = modules[y][0]
        run_len = 1
        for x in range(1, size):
            if modules[y][x] == run_color:
                run_len += 1
                if run_len == 5:
                    penalty += 3
                elif run_len > 5:
                    penalty += 1
            else:
                run_color = modules[y][x]
                run_len = 1

    for x in range(size):
        run_color = modules[0][x]
        run_len = 1
        for y in range(1, size):
            if modules[y][x] == run_color:
                run_len += 1
                if run_len == 5:
                    penalty += 3
                elif run_len > 5:
                    penalty += 1
            else:
                run_color = modules[y][x]
                run_len = 1

    for y in range(size - 1):
        for x in range(size - 1):
            c = modules[y][x]
            if c == modules[y][x + 1] == modules[y + 1][x] == modules[y + 1][x + 1]:
                penalty += 3

    pattern = [True, False, True, True, True, False, True]
    for y in range(size):
        for x in range(size - 6):
            if [modules[y][x + i] for i in range(7)] == pattern:
                left_ok = x >= 4 and all(not modules[y][x - j] for j in range(1, 5))
                right_ok = x + 7 <= size - 4 and all(not modules[y][x + 7 + j] for j in range(4))
                if left_ok or right_ok:
                    penalty += 40

    for x in range(size):
        for y in range(size - 6):
            if [modules[y + i][x] for i in range(7)] == pattern:
                up_ok = y >= 4 and all(not modules[y - j][x] for j in range(1, 5))
                down_ok = y + 7 <= size - 4 and all(not modules[y + 7 + j][x] for j in range(4))
                if up_ok or down_ok:
                    penalty += 40

    dark = sum(1 for row in modules for value in row if value)
    total = size * size
    k = abs(dark * 20 - total * 10) // total
    penalty += k * 10
    return penalty


def _rs_generator_poly(degree: int) -> List[int]:
    if degree < 1:
        raise ValueError("degree")
    result = [1]
    root = 1
    for _ in range(degree):
        result = _rs_poly_mul(result, [1, root])
        root = _rs_gf_mul(root, 0x02)
    return result


def _rs_remainder(data: List[int], generator: List[int]) -> List[int]:
    remainder = [0] * (len(generator) - 1)
    for byte in data:
        factor = byte ^ remainder.pop(0)
        remainder.append(0)
        for i in range(len(remainder)):
            remainder[i] ^= _rs_gf_mul(generator[i + 1], factor)
    return remainder


def _rs_poly_mul(p: List[int], q: List[int]) -> List[int]:
    out = [0] * (len(p) + len(q) - 1)
    for i, a in enumerate(p):
        for j, b in enumerate(q):
            out[i + j] ^= _rs_gf_mul(a, b)
    return out


def _rs_gf_mul(x: int, y: int) -> int:
    z = 0
    for i in range(8):
        if (y >> i) & 1:
            z ^= x << i
    for i in range(14, 7, -1):
        if (z >> i) & 1:
            z ^= 0x11D << (i - 8)
    return z & 0xFF
