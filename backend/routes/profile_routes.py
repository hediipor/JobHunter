"""
/profile endpoint — read and update user profile JSON
"""
import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Any, Dict

import user_settings
from config import settings

router = APIRouter(prefix="/profile", tags=["profile"])


@router.get("/")
def get_profile() -> Dict[str, Any]:
    try:
        with open(settings.profile_path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise HTTPException(404, "Profile not found")


@router.put("/")
def update_profile(data: Dict[str, Any]):
    first_setup = not settings.profile_path.exists() and not user_settings.SETTINGS_PATH.exists()
    with open(settings.profile_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    if first_setup:  # scans search the Settings lists: start them from the wizard's targets
        cfg = user_settings.load()
        cfg["search_terms"] = data.get("target_roles") or cfg["search_terms"]
        cfg["locations"] = data.get("target_locations") or cfg["locations"]
        user_settings.save(cfg)
    return {"ok": True}
