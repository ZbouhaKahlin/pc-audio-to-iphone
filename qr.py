"""
qr.py — the page's address as a QR code in the console, for the phone's camera.

Only what an address needs: bytes, up to 106 characters, lowest error correction.
Those sizes (versions 1 to 5) keep all data in one block, so this stays short, and
nobody who already set the project up has to install anything again.
"""

# Per version: data bytes, error correction bytes.
_SIZES = {1: (19, 7), 2: (34, 10), 3: (55, 15), 4: (80, 20), 5: (108, 26)}


def _multiply(a: int, b: int) -> int:
    """In the field QR codes calculate in: GF(256) with polynomial 0x11D."""
    result = 0
    while b:
        if b & 1:
            result ^= a
        a = a << 1 ^ (0x11D if a & 0x80 else 0)
        b >>= 1
    return result


def _correction(data: list[int], count: int) -> list[int]:
    """Reed-Solomon bytes: what is left of `data` after dividing by the generator."""
    generator, root = [1], 1
    for _ in range(count):
        generator = [a ^ _multiply(b, root) for a, b in zip(generator + [0], [0] + generator)]
        root = _multiply(root, 2)
    rest = data + [0] * count
    for i in range(len(data)):
        factor = rest[i]
        for k, g in enumerate(generator):
            rest[i + k] ^= _multiply(g, factor)
    return rest[len(data):]


def matrix(text: str) -> list[list[bool]]:
    """The code for `text`, True where it is dark."""
    raw = text.encode()
    version = next((v for v, (room, _) in _SIZES.items() if len(raw) + 2 <= room), None)
    if version is None:
        raise ValueError("too long for this QR code")
    room, corrections = _SIZES[version]
    # Mode "bytes", the length, the text, the end mark; then padding.
    bits = f"0100{len(raw):08b}" + "".join(f"{byte:08b}" for byte in raw) + "0000"
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    data += [0xEC if i % 2 == 0 else 0x11 for i in range(room - len(data))]
    data += _correction(data, corrections)

    size = 17 + 4 * version
    dark: list[list[bool | None]] = [[None] * size for _ in range(size)]

    def square(row: int, column: int, radius: int, rings: tuple[int, ...]) -> None:
        for r in range(max(0, row - radius), min(size, row + radius + 1)):
            for c in range(max(0, column - radius), min(size, column + radius + 1)):
                dark[r][c] = max(abs(r - row), abs(c - column)) in rings

    for row, column in ((3, 3), (3, size - 4), (size - 4, 3)):
        square(row, column, 4, (0, 1, 3))
    if version > 1:
        square(size - 7, size - 7, 2, (0, 2))
    for i in range(8, size - 8):
        dark[6][i] = dark[i][6] = i % 2 == 0

    # Error correction level L with mask 0, and its own correction bits.
    rest = form = 0b01000 << 10
    for shift in range(4, -1, -1):
        if rest >> (shift + 10) & 1:
            rest ^= 0x537 << shift
    form = (form | rest) ^ 0x5412
    for i in range(15):
        bit = bool(form >> i & 1)
        dark[i if i < 6 else i + 1 if i < 8 else size - 15 + i][8] = bit
        dark[8][size - 1 - i if i < 8 else 7 if i == 8 else 14 - i] = bit
    dark[size - 8][8] = True

    # The data snakes upwards and downwards in columns of two, from the right.
    stream = iter("".join(f"{byte:08b}" for byte in data))
    upwards = True
    for right in (*range(size - 1, 6, -2), 5, 3, 1):
        for row in range(size - 1, -1, -1) if upwards else range(size):
            for column in (right, right - 1):
                if dark[row][column] is None:
                    dark[row][column] = (next(stream, "0") == "1") ^ ((row + column) % 2 == 0)
        upwards = not upwards
    return dark


def console(text: str, margin: int = 2) -> str:
    """Two rows per line of text, so that it comes out square. The light parts are
    drawn: consoles are dark."""
    code = matrix(text)
    width = len(code) + 2 * margin
    empty = [False] * width
    rows = [empty] * margin + [
        [False] * margin + row + [False] * margin for row in code
    ] + [empty] * margin
    rows += [[True] * width] * (len(rows) % 2)
    blocks = {(False, False): "█", (False, True): "▀", (True, False): "▄", (True, True): " "}
    return "\n".join(
        "".join(blocks[above, below] for above, below in zip(*rows[i:i + 2]))
        for i in range(0, len(rows), 2)
    )
