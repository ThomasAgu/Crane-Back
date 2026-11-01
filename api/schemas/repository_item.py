from pydantic import BaseModel, Field

class RepositoryItemCreate(BaseModel):
    name: str
    description: str
    services: str
    app_id: int
    user_id: int


class RepositoryItemReject(BaseModel):
    message: str = Field(min_length=1)
