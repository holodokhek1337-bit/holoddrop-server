"""Честный исход раунда. Повторяется кем угодно по раскрытому сиду."""
import hmac, hashlib

EDGE_NUM, EDGE_DEN = 17, 20      # 0.85 — та же комиссия, что в приложении
MINMULT = 1.10
PMIN = 0.01


def roll(server_seed: str, client_seed: str, nonce: int, p_num: int, p_den: int):
    """
    h    = HMAC_SHA256(server_seed, client_seed + ":" + nonce)
    r32  = первые 4 байта h как uint32
    half = min(r32, 2^32 - r32)                — расстояние до низа шкалы
    win  = half * p_den * 2 < p_num * 2^32     — зона растёт симметрично от нуля
    """
    h = hmac.new(server_seed.encode(), f"{client_seed}:{nonce}".encode(), hashlib.sha256).digest()
    r32 = int.from_bytes(h[:4], "big")
    half = min(r32, 2**32 - r32)
    win = half * p_den * 2 < p_num * 2**32
    return {"r32": r32, "half": half, "win": win, "angle": r32 / 2**32 * 360}


def chance_fraction(bet_value: int, target_price: int):
    """Шанс дробью, а не float: только так проверка игрока совпадает с сервером бит в бит."""
    if bet_value <= 0 or target_price <= 0:
        return None
    if target_price / bet_value < MINMULT:
        return None                                  # цель слишком близкая
    p_num = EDGE_NUM * bet_value
    p_den = EDGE_DEN * target_price
    if p_num / p_den < PMIN:
        return None                                  # шанс ниже порога
    return {"p_num": p_num, "p_den": p_den, "p": p_num / p_den}
