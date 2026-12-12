import os

from fastapi import APIRouter

demo_router = APIRouter()


@demo_router.get("/api/demo-status")
def demo_status():
    return {"demo": os.environ.get("NEXUS_DEMO_SEED") == "1"}
