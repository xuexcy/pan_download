from __future__ import annotations

SBOX = bytes.fromhex(
    "637c777bf26b6fc53001672bfed7ab76"
    "ca82c97dfa5947f0add4a2af9ca472c0"
    "b7fd9326363ff7cc34a5e5f171d83115"
    "04c723c31896059a071280e2eb27b275"
    "09832c1a1b6e5aa0523bd6b329e32f84"
    "53d100ed20fcb15b6acbbe394a4c58cf"
    "d0efaafb434d338545f9027f503c9fa8"
    "51a3408f929d38f5bcb6da2110fff3d2"
    "cd0c13ec5f974417c4a77e3d645d1973"
    "60814fdc222a908846eeb814de5e0bdb"
    "e0323a0a4906245cc2d3ac629195e479"
    "e7c8376d8dd54ea96c56f4ea657aae08"
    "ba78252e1ca6b4c6e8dd741f4bbd8b8a"
    "703eb5664803f60e613557b986c11d9e"
    "e1f8981169d98e949b1e87e9ce5528df"
    "8ca1890dbfe6426841992d0fb054bb16"
)

INV_SBOX = bytes(256)
_buffer = bytearray(256)
for _i, _v in enumerate(SBOX):
    _buffer[_v] = _i
INV_SBOX = bytes(_buffer)
del _buffer, _i, _v

RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36, 0x6C, 0xD8, 0xAB, 0x4D)


def _xtime(value: int) -> int:
    return ((value << 1) ^ 0x1B) & 0xFF if value & 0x80 else (value << 1) & 0xFF


def _mul(left: int, right: int) -> int:
    result = 0
    while right:
        if right & 1:
            result ^= left
        left = _xtime(left)
        right >>= 1
    return result


MUL2 = bytes(_mul(a, 2) for a in range(256))
MUL3 = bytes(_mul(a, 3) for a in range(256))
MUL9 = bytes(_mul(a, 9) for a in range(256))
MUL11 = bytes(_mul(a, 11) for a in range(256))
MUL13 = bytes(_mul(a, 13) for a in range(256))
MUL14 = bytes(_mul(a, 14) for a in range(256))


class AES:
    def __init__(self, key: bytes):
        size = len(key)
        if size not in (16, 24, 32):
            raise ValueError("AES 密钥长度必须是 16 / 24 / 32 字节")
        self.rounds = size // 4 + 6
        word = [list(key[4 * i:4 * i + 4]) for i in range(len(key) // 4)]
        total = 4 * (self.rounds + 1)
        for index in range(len(key) // 4, total):
            temp = list(word[index - 1])
            if index % (size // 4) == 0:
                temp = temp[1:] + temp[:1]
                temp = [SBOX[b] for b in temp]
                temp[0] ^= RCON[index // (size // 4)]
            elif size == 32 and index % 8 == 4:
                temp = [SBOX[b] for b in temp]
            word.append([word[index - (size // 4)][i] ^ temp[i] for i in range(4)])
        self.round_keys = [sum(word[4 * r:4 * r + 4], []) for r in range(self.rounds + 1)]

    def _add_round_key(self, state: list[int], round_index: int) -> None:
        key = self.round_keys[round_index]
        for i in range(16):
            state[i] ^= key[i]

    def _shift_rows(self, state: list[int]) -> None:
        for row in range(1, 4):
            values = [state[row + 4 * col] for col in range(4)]
            values = values[row:] + values[:row]
            for col in range(4):
                state[row + 4 * col] = values[col]

    def _inv_shift_rows(self, state: list[int]) -> None:
        for row in range(1, 4):
            values = [state[row + 4 * col] for col in range(4)]
            values = values[-row:] + values[:-row]
            for col in range(4):
                state[row + 4 * col] = values[col]

    def _mix_columns(self, state: list[int]) -> None:
        for col in range(4):
            i = 4 * col
            a0, a1, a2, a3 = state[i], state[i + 1], state[i + 2], state[i + 3]
            state[i] = MUL2[a0] ^ MUL3[a1] ^ a2 ^ a3
            state[i + 1] = a0 ^ MUL2[a1] ^ MUL3[a2] ^ a3
            state[i + 2] = a0 ^ a1 ^ MUL2[a2] ^ MUL3[a3]
            state[i + 3] = MUL3[a0] ^ a1 ^ a2 ^ MUL2[a3]

    def _inv_mix_columns(self, state: list[int]) -> None:
        for col in range(4):
            i = 4 * col
            a0, a1, a2, a3 = state[i], state[i + 1], state[i + 2], state[i + 3]
            state[i] = MUL14[a0] ^ MUL11[a1] ^ MUL13[a2] ^ MUL9[a3]
            state[i + 1] = MUL9[a0] ^ MUL14[a1] ^ MUL11[a2] ^ MUL13[a3]
            state[i + 2] = MUL13[a0] ^ MUL9[a1] ^ MUL14[a2] ^ MUL11[a3]
            state[i + 3] = MUL11[a0] ^ MUL13[a1] ^ MUL9[a2] ^ MUL14[a3]

    def encrypt_block(self, block: bytes) -> bytes:
        if len(block) != 16:
            raise ValueError("AES 分组必须是 16 字节")
        state = list(block)
        self._add_round_key(state, 0)
        for round_index in range(1, self.rounds):
            state = [SBOX[b] for b in state]
            self._shift_rows(state)
            self._mix_columns(state)
            self._add_round_key(state, round_index)
        state = [SBOX[b] for b in state]
        self._shift_rows(state)
        self._add_round_key(state, self.rounds)
        return bytes(state)

    def decrypt_block(self, block: bytes) -> bytes:
        if len(block) != 16:
            raise ValueError("AES 分组必须是 16 字节")
        state = list(block)
        self._add_round_key(state, self.rounds)
        for round_index in range(self.rounds - 1, 0, -1):
            self._inv_shift_rows(state)
            state = [INV_SBOX[b] for b in state]
            self._add_round_key(state, round_index)
            self._inv_mix_columns(state)
        self._inv_shift_rows(state)
        state = [INV_SBOX[b] for b in state]
        self._add_round_key(state, 0)
        return bytes(state)


def _pad(data: bytes, size: int = 16) -> bytes:
    pad = size - len(data) % size
    return data + bytes([pad]) * pad


def _unpad(data: bytes) -> bytes:
    if not data:
        raise ValueError("密文为空")
    pad = data[-1]
    if pad < 1 or pad > 16 or data[-pad:] != bytes([pad]) * pad:
        raise ValueError("填充不合法")
    return data[:-pad]


def cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if len(iv) != 16:
        raise ValueError("IV 必须是 16 字节")
    cipher = AES(key)
    payload = _pad(data)
    previous = iv
    out = bytearray()
    for offset in range(0, len(payload), 16):
        block = bytes(a ^ b for a, b in zip(payload[offset:offset + 16], previous))
        previous = cipher.encrypt_block(block)
        out += previous
    return bytes(out)


def cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if len(iv) != 16:
        raise ValueError("IV 必须是 16 字节")
    if not data or len(data) % 16:
        raise ValueError("密文长度不是 16 的倍数")
    cipher = AES(key)
    previous = iv
    out = bytearray()
    for offset in range(0, len(data), 16):
        block = data[offset:offset + 16]
        plain = cipher.decrypt_block(block)
        out += bytes(a ^ b for a, b in zip(plain, previous))
        previous = block
    return _unpad(bytes(out))


def ecb_decrypt(key: bytes, data: bytes) -> bytes:
    if not data or len(data) % 16:
        raise ValueError("密文长度不是 16 的倍数")
    cipher = AES(key)
    out = bytearray()
    for offset in range(0, len(data), 16):
        out += cipher.decrypt_block(data[offset:offset + 16])
    return _unpad(bytes(out))


def _self_check() -> None:
    key128 = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    key256 = bytes.fromhex("000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f")
    plain = bytes.fromhex("00112233445566778899aabbccddeeff")
    assert AES(key128).encrypt_block(plain).hex() == "69c4e0d86a7b0430d8cdb78070b4c55a"
    assert AES(key256).encrypt_block(plain).hex() == "8ea2b7ca516745bfeafc49904b496089"
    assert AES(key128).decrypt_block(bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a")) == plain
    assert AES(key256).decrypt_block(bytes.fromhex("8ea2b7ca516745bfeafc49904b496089")) == plain
    iv = bytes(range(16))
    sealed = cbc_encrypt(key256, iv, b"hello 139")
    assert cbc_decrypt(key256, iv, sealed) == b"hello 139"
    short = b'{"account":"1","token":"t"}'
    padded = _pad(short)
    sealed = b"".join(AES(key128).encrypt_block(padded[i:i + 16]) for i in range(0, len(padded), 16))
    assert ecb_decrypt(key128, sealed) == short


if __name__ == "__main__":
    _self_check()
    print("aes ok")
