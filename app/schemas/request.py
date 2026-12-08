from pydantic import BaseModel, Field, field_validator


class Text2SQLRequest(BaseModel):
    # Retained for V1 clients. Ownership is based on the server-issued cookie.
    user_id: str | None = Field(default=None, max_length=128)
    question: str = Field(min_length=1, max_length=2000)
    datasource_id: str = Field(default="ecommerce_db", min_length=1, max_length=64)
    session_id: str | None = Field(default=None, max_length=128)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("question")
    @classmethod
    def strip_question(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("question must contain text")
        return value.strip()
