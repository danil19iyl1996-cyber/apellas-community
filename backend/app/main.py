
import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(
    title="Apellas Community API",
    version="1.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://t.me",
        "https://web.telegram.org"
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/")
async def home():
    return {
        "name": "Apellas Community",
        "status": "online"
    }

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.get("/api/info")
async def info():
    return {
        "app": "Apellas Community",
        "version": "1.0.0",
        "language": "ru"
    }
