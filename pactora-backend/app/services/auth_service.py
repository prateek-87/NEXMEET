import uuid
from datetime import datetime
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models import AuditEvent, User, Workspace
from app.schemas import UserRegister, UserLogin, TokenResponse
from app.utils.security import verify_password, get_password_hash, create_access_token, create_refresh_token, decode_token
from fastapi import HTTPException, status


class AuthService:
    @staticmethod
    async def register(data: UserRegister, db: AsyncSession) -> User:
        result = await db.execute(select(User).where(User.email == data.email))
        if result.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Email already registered")

        # Create default workspace
        workspace = Workspace(name=f"{data.name}'s Workspace")
        db.add(workspace)
        await db.flush()

        user = User(
            name=data.name,
            email=data.email,
            hashed_password=get_password_hash(data.password),
            preferred_language=data.preferred_language,
            workspace_id=workspace.id,
        )
        db.add(user)
        await db.flush()
        db.add(AuditEvent(
            actor_id=user.id,
            event_type="user_registered",
            metadata={"user_id": str(user.id), "email": user.email, "name": user.name},
        ))
        await db.commit()
        await db.refresh(user)
        return user

    @staticmethod
    async def login(data: UserLogin, db: AsyncSession) -> TokenResponse:
        result = await db.execute(select(User).where(User.email == data.email))
        user = result.scalar_one_or_none()
        if not user or not verify_password(data.password, user.hashed_password):
            raise HTTPException(status_code=401, detail="Invalid credentials")
        if not user.is_active:
            raise HTTPException(status_code=403, detail="Account disabled")

        db.add(AuditEvent(
            actor_id=user.id,
            event_type="user_login",
            metadata={"user_id": str(user.id), "email": user.email, "name": user.name},
        ))
        await db.commit()

        access_token = create_access_token({"sub": str(user.id)})
        refresh_token = create_refresh_token({"sub": str(user.id)})
        return TokenResponse(access_token=access_token, refresh_token=refresh_token, user=user)

    @staticmethod
    async def refresh(refresh_token: str, db: AsyncSession) -> TokenResponse:
        payload = decode_token(refresh_token)
        if payload.get("type") != "refresh":
            raise HTTPException(status_code=401, detail="Invalid refresh token")
        user_id = payload.get("sub")
        result = await db.execute(select(User).where(User.id == uuid.UUID(user_id)))
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=401, detail="User not found")
        access_token = create_access_token({"sub": str(user.id)})
        new_refresh_token = create_refresh_token({"sub": str(user.id)})
        return TokenResponse(access_token=access_token, refresh_token=new_refresh_token, user=user)
