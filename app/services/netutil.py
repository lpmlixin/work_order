"""网络相关小工具：PG inet 列的输入清洗。"""
from ipaddress import ip_address


def valid_ip(value: str | None) -> str | None:
    """PG inet 列只接受合法 IP。

    TestClient 的 host 是 "testclient"、反向代理可能带非标 X-Forwarded-For，
    这些值直接写 inet 列会抛 InvalidTextRepresentation 并拖垮主业务。
    非合法值一律存 NULL（审计的 IP 可空，不影响证据链其它字段）。
    """
    if not value:
        return None
    try:
        ip_address(value)
        return value
    except ValueError:
        return None
