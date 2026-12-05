"""请求验签。

签名对象是**原始字节**：平台侧用 ``json.dumps(payload, sort_keys=True)`` 序列化后
对 body 做 HMAC-SHA256。Agent 必须先取 ``await request.body()`` 再验签，
不能"解析成 dict 后重新序列化"——键顺序、空格、非 ASCII 转义都可能变，签名必然对不上。
"""

from __future__ import annotations

import hashlib
import hmac

#: 请求体上限。五个端点的 payload 都是小 JSON，超过这个量级只可能是攻击或 bug。
MAX_BODY_BYTES = 64 * 1024


def sign(token: str, body: bytes) -> str:
    return hmac.new(token.encode("utf-8"), body, hashlib.sha256).hexdigest()


def verify(token: str, body: bytes, signature: str) -> bool:
    """常数时间比较，避免按字节时间差猜签名。"""
    if not token or not signature:
        return False
    expected = sign(token, body)
    return hmac.compare_digest(expected, signature.strip().lower())


class SignatureError(Exception):
    """验签失败：统一映射为 401，不区分"没带"和"算错了"，避免给探测者信息。"""
