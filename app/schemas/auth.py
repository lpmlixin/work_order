from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)
    tenant_no: str = "DEMO"


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user_id: int
    username: str
    display_name: str
    tenant_id: int
    roles: list[str]
    permissions: list[str]
    mfa_enabled: bool


class MeResponse(BaseModel):
    user_id: int
    username: str
    tenant_id: int
    tenant_no: str
    roles: list[str]
    permissions: list[str]
