"""TickBitmap.nextInitializedTickWithinOneWord port (bitmap = dict word -> 256-bit int; missing word = 0)."""
from __future__ import annotations

_MASK256 = (1 << 256) - 1


def next_initialized_tick_within_one_word(bitmap: dict[int, int], tick: int, tick_spacing: int,
                                          lte: bool) -> tuple[int, bool]:
    compressed = tick // tick_spacing          # floor division == Solidity's "round toward -inf" fix-up
    if lte:
        word_pos, bit_pos = compressed >> 8, compressed & 255
        masked = bitmap.get(word_pos, 0) & ((1 << (bit_pos + 1)) - 1)
        if masked:
            return (compressed - (bit_pos - (masked.bit_length() - 1))) * tick_spacing, True
        return (compressed - bit_pos) * tick_spacing, False
    compressed += 1
    word_pos, bit_pos = compressed >> 8, compressed & 255
    masked = bitmap.get(word_pos, 0) & (_MASK256 & ~((1 << bit_pos) - 1))
    if masked:
        lsb = (masked & -masked).bit_length() - 1
        return (compressed + (lsb - bit_pos)) * tick_spacing, True
    return (compressed + (255 - bit_pos)) * tick_spacing, False
