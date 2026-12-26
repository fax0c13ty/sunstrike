import os
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from sunstrike import Sunstrike

from models import User

engine = create_engine(os.environ["DATABASE_URL"])
app = FastAPI(title="Safe update")
Sunstrike(app, monitor=False)


def get_session() -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as session:
        yield session


Database = Annotated[Session, Depends(get_session)]


class UserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=64)


class PublicUser(BaseModel):
    id: int
    display_name: str


def public_user(user: User) -> PublicUser:
    return PublicUser(id=user.id, display_name=user.username)


@app.post("/users", status_code=201)
def create_user(data: UserCreate, db: Database) -> PublicUser:
    user = User(username=data.username)
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Username already exists") from None
    return public_user(user)


@app.get("/users")
def list_users(db: Database) -> list[PublicUser]:
    return [public_user(user) for user in db.scalars(select(User).order_by(User.id))]


@app.get("/health")
def health(db: Database) -> dict[str, str]:
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    return {"status": "ok"}
