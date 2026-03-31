import os
import uuid
import subprocess
import tempfile
from pathlib import Path
from datetime import datetime

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import create_engine, Column, String, Text, Integer, DateTime
from sqlalchemy.orm import declarative_base, sessionmaker
from google import genai

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./iacgen.db")
MAX_RETRIES = 3
PROMPTS_DIR = Path(__file__).parent / "prompts"
TERRAFORM_BIN = os.getenv("TERRAFORM_BINARY", os.path.expanduser("~/bin/terraform"))

client = genai.Client(api_key=GEMINI_API_KEY)

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False} if "sqlite" in DATABASE_URL else {})
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()


class Config(Base):
    __tablename__ = "configs"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    prompt = Column(Text, nullable=False)
    target_type = Column(String, nullable=False)
    generated_code = Column(Text, default="")
    validation_status = Column(String, default="pending")  # pending | valid | invalid
    validation_errors = Column(Text, default="")
    approval_status = Column(String, default="pending_review")  # pending_review | approved | rejected
    retry_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


Base.metadata.create_all(bind=engine)

# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

class GenerateRequest(BaseModel):
    prompt: str
    target_type: str  # "terraform" or "kubernetes"


class ConfigOut(BaseModel):
    id: str
    prompt: str
    target_type: str
    generated_code: str
    validation_status: str
    validation_errors: str
    approval_status: str
    retry_count: int
    created_at: datetime

    class Config:
        from_attributes = True

# ---------------------------------------------------------------------------
# LLM helpers
# ---------------------------------------------------------------------------

def load_system_prompt(target_type: str) -> str:
    path = PROMPTS_DIR / f"{target_type}.txt"
    return path.read_text()


def strip_fences(text: str) -> str:
    """Remove markdown code fences if the LLM wraps its output."""
    lines = text.strip().splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines)


def generate_code(prompt: str, target_type: str) -> str:
    system = load_system_prompt(target_type)
    resp = client.models.generate_content(
        model="gemini-3-flash-preview",
        contents=prompt,
        config=genai.types.GenerateContentConfig(system_instruction=system),
    )
    return strip_fences(resp.text)


def correct_code(prompt: str, code: str, errors: str, target_type: str) -> str:
    system = load_system_prompt(target_type)
    correction_prompt = (
        f"The following {target_type} code was generated for this request:\n"
        f"REQUEST: {prompt}\n\n"
        f"CODE:\n{code}\n\n"
        f"It failed validation with these errors:\n{errors}\n\n"
        f"Fix the code. Output ONLY the corrected code, nothing else."
    )
    resp = client.models.generate_content(
        model="gemini-3-flash-preview",
        contents=correction_prompt,
        config=genai.types.GenerateContentConfig(system_instruction=system),
    )
    return strip_fences(resp.text)

# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------

def validate_terraform(code: str) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as tmpdir:
        tf_file = Path(tmpdir) / "main.tf"
        tf_file.write_text(code)
        # terraform init
        r = subprocess.run(
            [TERRAFORM_BIN, f"-chdir={tmpdir}", "init", "-backend=false", "-no-color"],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            return False, r.stderr or r.stdout
        # terraform validate
        r = subprocess.run(
            [TERRAFORM_BIN, f"-chdir={tmpdir}", "validate", "-no-color"],
            capture_output=True, text=True, timeout=30,
        )
        return r.returncode == 0, r.stderr or r.stdout


def validate_kubernetes(code: str) -> tuple[bool, str]:
    with tempfile.NamedTemporaryFile(suffix=".yaml", mode="w", delete=False) as f:
        f.write(code)
        f.flush()
        tmp_path = f.name
    try:
        r = subprocess.run(
            ["kubectl", "apply", "--dry-run=client", "-f", tmp_path],
            capture_output=True, text=True, timeout=30,
        )
        return r.returncode == 0, r.stderr or r.stdout
    finally:
        os.unlink(tmp_path)


def validate_code(code: str, target_type: str) -> tuple[bool, str]:
    try:
        if target_type == "terraform":
            return validate_terraform(code)
        else:
            return validate_kubernetes(code)
    except FileNotFoundError:
        return False, f"{target_type} CLI tool not found. Install terraform or kubectl."
    except subprocess.TimeoutExpired:
        return False, "Validation timed out."

# ---------------------------------------------------------------------------
# Generate-validate-retry orchestration
# ---------------------------------------------------------------------------

def generate_and_validate(prompt: str, target_type: str) -> Config:
    db = SessionLocal()
    try:
        code = generate_code(prompt, target_type)
        cfg = Config(prompt=prompt, target_type=target_type, generated_code=code)
        db.add(cfg)

        for attempt in range(MAX_RETRIES + 1):
            ok, msg = validate_code(cfg.generated_code, target_type)
            if ok:
                cfg.validation_status = "valid"
                cfg.validation_errors = ""
                cfg.approval_status = "pending_review"
                break
            else:
                cfg.validation_status = "invalid"
                cfg.validation_errors = msg
                cfg.retry_count = attempt + 1
                if attempt < MAX_RETRIES:
                    cfg.generated_code = correct_code(prompt, cfg.generated_code, msg, target_type)

        db.commit()
        db.refresh(cfg)
        return cfg
    finally:
        db.close()

# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
app = FastAPI(title="IaC Generator")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.post("/generate", response_model=ConfigOut)
def api_generate(req: GenerateRequest):
    if req.target_type not in ("terraform", "kubernetes"):
        raise HTTPException(400, "target_type must be 'terraform' or 'kubernetes'")
    try:
        cfg = generate_and_validate(req.prompt, req.target_type)
        return cfg
    except Exception as e:
        raise HTTPException(502, f"LLM or validation error: {e}")


@app.get("/queue", response_model=list[ConfigOut])
def api_queue():
    db = SessionLocal()
    try:
        rows = db.query(Config).filter(
            Config.validation_status == "valid",
            Config.approval_status == "pending_review",
        ).order_by(Config.created_at.desc()).all()
        return rows
    finally:
        db.close()


@app.post("/queue/{config_id}/approve", response_model=ConfigOut)
def api_approve(config_id: str):
    db = SessionLocal()
    try:
        cfg = db.query(Config).filter(Config.id == config_id).first()
        if not cfg:
            raise HTTPException(404, "Config not found")
        cfg.approval_status = "approved"
        db.commit()
        db.refresh(cfg)
        return cfg
    finally:
        db.close()


@app.post("/queue/{config_id}/reject", response_model=ConfigOut)
def api_reject(config_id: str):
    db = SessionLocal()
    try:
        cfg = db.query(Config).filter(Config.id == config_id).first()
        if not cfg:
            raise HTTPException(404, "Config not found")
        cfg.approval_status = "rejected"
        db.commit()
        db.refresh(cfg)
        return cfg
    finally:
        db.close()


@app.get("/audit", response_model=list[ConfigOut])
def api_audit():
    db = SessionLocal()
    try:
        rows = db.query(Config).order_by(Config.created_at.desc()).all()
        return rows
    finally:
        db.close()
