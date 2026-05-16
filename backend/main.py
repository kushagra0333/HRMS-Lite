import base64
import hashlib
import os
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import Depends, FastAPI, Header, HTTPException, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from jose import JWTError, jwt
from pydantic import BaseModel, EmailStr, Field
from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.uri_parser import parse_uri


BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent


def load_env_file() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return

    for raw_line in env_path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


load_env_file()

REACT_BUILD_DIR = BASE_DIR / "react_build"
if not REACT_BUILD_DIR.exists():
    REACT_BUILD_DIR = PROJECT_ROOT / "frontend" / "build"
STATIC_DIR = REACT_BUILD_DIR / "static"

SECRET_KEY = os.getenv(
    "SECRET_KEY",
    "django-insecure-r4dp%tuf$b*)=icbxtv_a91!%az7^jr!k8gy-&pl%c8@9faiml",
)
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_DAYS = 1
REFRESH_TOKEN_EXPIRE_DAYS = 7
MONGODB_URL = os.getenv("MONGODB_URL", "mongodb://localhost:27017/hrms_db")

DEPLOYMENT_METADATA = {
    "platform": "railway" if os.getenv("RAILWAY_ENVIRONMENT_NAME") else "local",
    "environment": os.getenv("RAILWAY_ENVIRONMENT_NAME", "local"),
    "public_domain": os.getenv("RAILWAY_PUBLIC_DOMAIN"),
    "snapshot_id": os.getenv("RAILWAY_SNAPSHOT_ID"),
    "git_commit_sha": os.getenv("RAILWAY_GIT_COMMIT_SHA"),
    "git_branch": os.getenv("RAILWAY_GIT_BRANCH"),
    "git_repo": os.getenv("RAILWAY_GIT_REPO_NAME"),
}

def get_database_name() -> str:
    parsed = parse_uri(MONGODB_URL)
    return parsed.get("database") or os.getenv("MONGODB_DB", "hrms_db")


mongo_client = MongoClient(MONGODB_URL)
db = mongo_client[get_database_name()]

users_collection = db["users"]
employees_collection = db["employees_employee"]
attendance_collection = db["attendance_attendance"]
leaves_collection = db["leaves_leave"]
projects_collection = db["tasks_project"]
tasks_collection = db["tasks_task"]


def ensure_indexes() -> None:
    try:
        users_collection.create_index([("username", ASCENDING)], unique=True)
        users_collection.create_index([("email", ASCENDING)], unique=True)
        employees_collection.create_index([("employee_id", ASCENDING)], unique=True)
        employees_collection.create_index([("email", ASCENDING)], unique=True)
        attendance_collection.create_index(
            [("employee", ASCENDING), ("date", ASCENDING)], unique=True
        )
    except Exception as e:
        print(f"DATABASE WARNING: Could not create indexes (likely disk space): {e}")


def next_legacy_id(collection) -> int:
    last_doc = collection.find_one(sort=[("id", DESCENDING)])
    last_id = last_doc.get("id", 0) if last_doc else 0
    try:
        return int(last_id) + 1
    except Exception:
        return 1


def normalize_object_id(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, str):
        return value
    return str(value)


def to_object_id(value: str, field_name: str = "id") -> ObjectId:
    try:
        return ObjectId(value)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"Invalid {field_name}") from exc


def iso_datetime(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def generate_employee_id(username: str, fallback_id: Any) -> str:
    normalized_username = re.sub(r"[^A-Z0-9]+", "_", (username or "").strip().upper()).strip("_")
    if normalized_username:
        return normalized_username
    return f"EMP_{str(fallback_id).replace('-', '').upper()[-8:]}"


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 390000)
    salt_b64 = base64.b64encode(salt).decode("ascii")
    digest_b64 = base64.b64encode(digest).decode("ascii")
    return f"pbkdf2_sha256$390000${salt_b64}${digest_b64}"


def verify_password(plain_password: str, hashed_password: str) -> bool:
    if not hashed_password:
        return False

    if hashed_password.startswith("pbkdf2_sha256$"):
        try:
            _, iterations, salt_b64, digest_b64 = hashed_password.split("$", 3)
            salt = base64.b64decode(salt_b64.encode("ascii"))
            expected_digest = base64.b64decode(digest_b64.encode("ascii"))
            candidate_digest = hashlib.pbkdf2_hmac(
                "sha256",
                plain_password.encode("utf-8"),
                salt,
                int(iterations),
            )
            return secrets.compare_digest(candidate_digest, expected_digest)
        except Exception:
            return False

    return False


def create_token(subject: str, token_type: str, expires_delta: timedelta) -> str:
    payload = {
        "sub": subject,
        "type": token_type,
        "exp": datetime.utcnow() + expires_delta,
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def serialize_user(user_doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": normalize_object_id(user_doc.get("_id")),
        "username": user_doc.get("username"),
        "email": user_doc.get("email"),
        "role": user_doc.get("role"),
        "employee_id": user_doc.get("employee_id"),
    }


def serialize_employee(employee_doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": employee_doc.get("id", normalize_object_id(employee_doc.get("_id"))),
        "user": normalize_object_id(employee_doc.get("user_id")),
        "employee_id": employee_doc.get("employee_id"),
        "name": employee_doc.get("name"),
        "email": employee_doc.get("email"),
        "department": employee_doc.get("department"),
        "role": employee_doc.get("role", "employee"),
        "created_at": iso_datetime(employee_doc.get("created_at")),
    }


def serialize_attendance(record: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": normalize_object_id(record.get("_id")),
        "employee": record.get("employee"),
        "date": record.get("date"),
        "status": record.get("status"),
    }


def serialize_leave(leave_doc: Dict[str, Any], employee_doc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    leave_id = normalize_object_id(leave_doc.get("_id"))
    return {
        "id": leave_id,
        "_id": leave_id,
        "employee": leave_doc.get("employee_id"),
        "employee_id": employee_doc.get("employee_id") if employee_doc else None,
        "employee_name": employee_doc.get("name") if employee_doc else None,
        "start_date": leave_doc.get("start_date"),
        "end_date": leave_doc.get("end_date"),
        "reason": leave_doc.get("reason"),
        "status": leave_doc.get("status", "Pending"),
        "applied_on": iso_datetime(leave_doc.get("applied_on")),
    }


def serialize_task(
    task_doc: Dict[str, Any],
    employees_by_id: Dict[str, Dict[str, Any]],
    projects_by_id: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    assigned_to_id = task_doc.get("assigned_to_id", normalize_object_id(task_doc.get("assigned_to")))
    assigned_by_id = task_doc.get("assigned_by_id", normalize_object_id(task_doc.get("assigned_by")))
    project_id = task_doc.get("project_id", normalize_object_id(task_doc.get("project")))
    return {
        "id": task_doc.get("id", normalize_object_id(task_doc.get("_id"))),
        "title": task_doc.get("title"),
        "description": task_doc.get("description"),
        "assigned_to": assigned_to_id,
        "assigned_by": assigned_by_id,
        "project": project_id,
        "priority": task_doc.get("priority", "medium"),
        "deadline": task_doc.get("deadline"),
        "status": task_doc.get("status", "pending"),
        "checklist": task_doc.get("checklist", []),
        "completion_notes": task_doc.get("completion_notes"),
        "created_at": iso_datetime(task_doc.get("created_at")),
        "updated_at": iso_datetime(task_doc.get("updated_at")),
        "assigned_to_name": employees_by_id.get(assigned_to_id, {}).get("name"),
        "assigned_by_name": employees_by_id.get(assigned_by_id, {}).get("name"),
        "project_title": projects_by_id.get(project_id, {}).get("title"),
    }


def serialize_project(
    project_doc: Dict[str, Any],
    employees_by_id: Dict[str, Dict[str, Any]],
    tasks_for_project: List[Dict[str, Any]],
) -> Dict[str, Any]:
    member_ids = list(project_doc.get("members", []))
    member_details = [
        {
            "id": member_id,
            "name": employees_by_id.get(member_id, {}).get("name"),
            "employee_id": employees_by_id.get(member_id, {}).get("employee_id"),
            "role": employees_by_id.get(member_id, {}).get("role"),
        }
        for member_id in member_ids
        if member_id in employees_by_id
    ]
    return {
        "id": project_doc.get("id", normalize_object_id(project_doc.get("_id"))),
        "title": project_doc.get("title"),
        "description": project_doc.get("description"),
        "deadline": project_doc.get("deadline"),
        "status": project_doc.get("status", "pending"),
        "members": member_ids,
        "member_details": member_details,
        "tasks": tasks_for_project,
        "created_at": iso_datetime(project_doc.get("created_at")),
        "updated_at": iso_datetime(project_doc.get("updated_at")),
    }


def get_employee_for_user(user_doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if user_doc.get("employee_legacy_id") is not None:
        employee = employees_collection.find_one({"id": user_doc["employee_legacy_id"]})
        if employee:
            return employee
    if user_doc.get("employee_doc_id"):
        employee = employees_collection.find_one({"_id": user_doc["employee_doc_id"]})
        if employee:
            return employee
    if user_doc.get("employee_id"):
        return employees_collection.find_one({"employee_id": user_doc["employee_id"]})
    return None


def get_current_user(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authentication credentials were not provided.")

    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("type") != "access":
            raise HTTPException(status_code=401, detail="Invalid access token")
        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(status_code=401, detail="Invalid token payload")
    except JWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid token") from exc

    user_doc = users_collection.find_one({"_id": to_object_id(user_id, "user")})
    if not user_doc:
        raise HTTPException(status_code=401, detail="User not found")
    return user_doc


def require_admin(user_doc: Dict[str, Any]) -> None:
    if user_doc.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")


def parse_public_int_id(value: Any, field_name: str) -> int:
    try:
        return int(value)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"Invalid {field_name}") from exc


class RegisterPayload(BaseModel):
    username: str
    password: str
    email: EmailStr
    first_name: str
    department: str
    role: str = "employee"


class TokenPayload(BaseModel):
    username: str
    password: str


class RefreshPayload(BaseModel):
    refresh: str


class EmployeeCreatePayload(BaseModel):
    employee_id: str
    name: str
    email: EmailStr
    department: str
    role: str = "employee"


class AttendanceCreatePayload(BaseModel):
    employee: Optional[str] = None
    date: str
    status: str


class LeaveCreatePayload(BaseModel):
    start_date: str
    end_date: str
    reason: str


class ProjectPayload(BaseModel):
    title: str
    description: str
    deadline: str
    members: List[str]
    status: str = "pending"


class ChecklistItem(BaseModel):
    text: str
    completed: bool = False


class TaskCreatePayload(BaseModel):
    title: str
    description: str
    assigned_to: str
    project: str
    priority: str = "medium"
    deadline: str
    status: str = "pending"
    checklist: List[ChecklistItem] = Field(default_factory=list)
    completion_notes: Optional[str] = None


class TaskStatusPayload(BaseModel):
    status: str


class TaskChecklistPayload(BaseModel):
    checklist: List[ChecklistItem]


class TaskPatchPayload(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    assigned_to: Optional[str] = None
    project: Optional[str] = None
    priority: Optional[str] = None
    deadline: Optional[str] = None
    status: Optional[str] = None
    checklist: Optional[List[ChecklistItem]] = None
    completion_notes: Optional[str] = None


app = FastAPI(title="HRMS API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def startup_event() -> None:
    # Safely log connection host
    try:
        parsed = parse_uri(MONGODB_URL)
        host = parsed.get("nodelist")[0][0] if parsed.get("nodelist") else "unknown"
        print(f"Connecting to MongoDB host: {host}")
    except Exception:
        print("Connecting to MongoDB (URL parsing failed)")

    ensure_indexes()
    print(
        "Deployment metadata: environment=%s commit=%s branch=%s snapshot=%s domain=%s"
        % (
            os.getenv("RAILWAY_ENVIRONMENT_NAME", "local"),
            os.getenv("RAILWAY_GIT_COMMIT_SHA", "unknown"),
            os.getenv("RAILWAY_GIT_BRANCH", "unknown"),
            os.getenv("RAILWAY_SNAPSHOT_ID", "unknown"),
            os.getenv("RAILWAY_PUBLIC_DOMAIN", "unknown"),
        )
    )


@app.get("/api/deploy-info/")
def deploy_info() -> Dict[str, Any]:
    return {
        "deployment": DEPLOYMENT_METADATA,
        "employee_id_strategy": "generate_employee_id",
    }


@app.post("/api/auth/register/", status_code=201)
def register(payload: RegisterPayload) -> Dict[str, Any]:
    if users_collection.find_one({"username": payload.username}):
        return JSONResponse(
            status_code=400,
            content={"username": ["A user with that username already exists."]},
        )
    if users_collection.find_one({"email": payload.email}):
        return JSONResponse(
            status_code=400,
            content={"email": ["A user with that email already exists."]},
        )
    if employees_collection.find_one({"email": payload.email}):
        return JSONResponse(
            status_code=400,
            content={"email": ["An employee profile with that email already exists. Please contact an administrator."]},
        )

    provisional_id = ObjectId()
    employee_legacy_id = next_legacy_id(employees_collection)
    employee_id = generate_employee_id(payload.username, provisional_id)
    if employees_collection.find_one({"employee_id": employee_id}):
        return JSONResponse(
            status_code=400,
            content={"username": ["Generated employee ID already exists."]},
        )

    now = datetime.utcnow()
    employee_doc = {
        "_id": ObjectId(),
        "id": employee_legacy_id,
        "employee_id": employee_id,
        "name": payload.first_name,
        "email": payload.email,
        "department": payload.department,
        "role": payload.role,
        "created_at": now,
    }
    user_doc = {
        "_id": provisional_id,
        "username": payload.username,
        "email": payload.email,
        "first_name": payload.first_name,
        "password_hash": hash_password(payload.password),
        "role": payload.role,
        "employee_id": employee_id,
        "employee_legacy_id": employee_legacy_id,
        "employee_doc_id": employee_doc["_id"],
        "department": payload.department,
        "created_at": now,
    }
    employee_doc["user_id"] = employee_legacy_id

    users_collection.insert_one(user_doc)
    try:
        employees_collection.insert_one(employee_doc)
    except Exception:
        users_collection.delete_one({"_id": provisional_id})
        raise
    return {
        "username": payload.username,
        "email": payload.email,
        "first_name": payload.first_name,
    }


@app.post("/api/token/")
def login(payload: TokenPayload) -> Dict[str, str]:
    user_doc = users_collection.find_one({"username": payload.username})
    if not user_doc or not verify_password(payload.password, user_doc.get("password_hash", "")):
        raise HTTPException(status_code=401, detail="No active account found with given credentials")

    subject = str(user_doc["_id"])
    return {
        "access": create_token(subject, "access", timedelta(days=ACCESS_TOKEN_EXPIRE_DAYS)),
        "refresh": create_token(subject, "refresh", timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)),
    }


@app.post("/api/token/refresh/")
def refresh_token(payload: RefreshPayload) -> Dict[str, str]:
    try:
        token_payload = jwt.decode(payload.refresh, SECRET_KEY, algorithms=[ALGORITHM])
        if token_payload.get("type") != "refresh":
            raise HTTPException(status_code=401, detail="Invalid refresh token")
        subject = token_payload.get("sub")
        if not subject:
            raise HTTPException(status_code=401, detail="Invalid refresh token")
    except JWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid refresh token") from exc

    return {
        "access": create_token(subject, "access", timedelta(days=ACCESS_TOKEN_EXPIRE_DAYS))
    }


@app.get("/api/me/")
def me(current_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return serialize_user(current_user)


@app.get("/api/employees/")
def list_employees(current_user: Dict[str, Any] = Depends(get_current_user)) -> List[Dict[str, Any]]:
    del current_user
    employees = employees_collection.find().sort("created_at", DESCENDING)
    return [serialize_employee(employee) for employee in employees]


@app.post("/api/employees/", status_code=201)
def create_employee(
    payload: EmployeeCreatePayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    require_admin(current_user)
    if employees_collection.find_one({"employee_id": payload.employee_id}):
        raise HTTPException(status_code=400, detail="Employee ID already exists")
    if employees_collection.find_one({"email": payload.email}):
        raise HTTPException(status_code=400, detail="Email already exists")

    employee_doc = {
        "id": next_legacy_id(employees_collection),
        "employee_id": payload.employee_id,
        "name": payload.name,
        "email": payload.email,
        "department": payload.department,
        "role": payload.role,
        "created_at": datetime.utcnow(),
    }
    employee_doc["user_id"] = employee_doc["id"]
    result = employees_collection.insert_one(employee_doc)
    employee_doc["_id"] = result.inserted_id
    return serialize_employee(employee_doc)


@app.get("/api/employees/{employee_id}/")
def get_employee(
    employee_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    del current_user
    employee = employees_collection.find_one({"employee_id": employee_id})
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    return serialize_employee(employee)


@app.delete("/api/employees/{employee_id}/", status_code=204)
def delete_employee(
    employee_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Response:
    require_admin(current_user)
    result = employees_collection.delete_one({"employee_id": employee_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Employee not found")
    attendance_collection.delete_many({"employee": employee_id})
    return Response(status_code=204)


@app.get("/api/attendance/")
def list_attendance(current_user: Dict[str, Any] = Depends(get_current_user)) -> List[Dict[str, Any]]:
    if current_user.get("role") == "admin":
        query: Dict[str, Any] = {}
    else:
        query = {"employee": current_user.get("employee_id")}
    records = attendance_collection.find(query).sort("date", DESCENDING)
    return [serialize_attendance(record) for record in records]


@app.post("/api/attendance/", status_code=201)
def create_attendance(
    payload: AttendanceCreatePayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    employee_id = payload.employee if current_user.get("role") == "admin" and payload.employee else current_user.get("employee_id")
    if not employee_id:
        raise HTTPException(status_code=400, detail="User is not linked to an Employee profile.")
    if not employees_collection.find_one({"employee_id": employee_id}):
        raise HTTPException(status_code=404, detail="Employee not found")
    if attendance_collection.find_one({"employee": employee_id, "date": payload.date}):
        return JSONResponse(
            status_code=400,
            content=["Attendance already marked for this date."],
        )

    record = {"employee": employee_id, "date": payload.date, "status": payload.status}
    result = attendance_collection.insert_one(record)
    record["_id"] = result.inserted_id
    return serialize_attendance(record)


@app.get("/api/leaves/")
def list_leaves(current_user: Dict[str, Any] = Depends(get_current_user)) -> List[Dict[str, Any]]:
    if current_user.get("role") == "admin":
        query = {}
    else:
        employee = get_employee_for_user(current_user)
        if not employee:
            return []
        query = {"employee_id": employee["id"]}
    leaves = list(leaves_collection.find(query).sort("applied_on", DESCENDING))
    employee_ids = list({leave.get("employee_id") for leave in leaves if leave.get("employee_id") is not None})
    employees = {
        employee["id"]: employee
        for employee in employees_collection.find({"id": {"$in": employee_ids}})
    }
    return [serialize_leave(leave, employees.get(leave.get("employee_id"))) for leave in leaves]


@app.post("/api/leaves/", status_code=201)
def create_leave(
    payload: LeaveCreatePayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    employee = get_employee_for_user(current_user)
    if not employee:
        raise HTTPException(status_code=400, detail="User is not linked to an Employee profile.")

    leave_doc = {
        "employee_id": employee["id"],
        "start_date": payload.start_date,
        "end_date": payload.end_date,
        "reason": payload.reason,
        "status": "Pending",
        "applied_on": datetime.utcnow(),
    }
    result = leaves_collection.insert_one(leave_doc)
    leave_doc["_id"] = result.inserted_id
    return serialize_leave(leave_doc, employee)


def get_leave_or_404(leave_id: str) -> Dict[str, Any]:
    leave = leaves_collection.find_one({"_id": to_object_id(leave_id, "leave")})
    if not leave:
        raise HTTPException(status_code=404, detail="Leave not found")
    return leave


@app.patch("/api/leaves/{leave_id}/approve/")
def approve_leave(
    leave_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, str]:
    require_admin(current_user)
    leave = get_leave_or_404(leave_id)
    leaves_collection.update_one({"_id": leave["_id"]}, {"$set": {"status": "Approved"}})
    return {"status": "leave approved"}


@app.patch("/api/leaves/{leave_id}/reject/")
def reject_leave(
    leave_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, str]:
    require_admin(current_user)
    leave = get_leave_or_404(leave_id)
    leaves_collection.update_one({"_id": leave["_id"]}, {"$set": {"status": "Rejected"}})
    return {"status": "leave rejected"}


def load_employees_by_id() -> Dict[str, Dict[str, Any]]:
    return {
        employee["id"]: employee
        for employee in employees_collection.find()
        if employee.get("id") is not None
    }


def load_projects_by_id() -> Dict[str, Dict[str, Any]]:
    return {
        project["id"]: project
        for project in projects_collection.find()
        if project.get("id") is not None
    }


@app.get("/api/projects/")
def list_projects(current_user: Dict[str, Any] = Depends(get_current_user)) -> List[Dict[str, Any]]:
    employees_by_id = load_employees_by_id()
    own_employee = get_employee_for_user(current_user)
    if current_user.get("role") == "admin":
        projects = list(projects_collection.find())
    elif own_employee:
        projects = list(projects_collection.find({"members": own_employee["id"]}))
    else:
        projects = []

    project_ids = [project["id"] for project in projects if project.get("id") is not None]
    tasks = list(tasks_collection.find({"project_id": {"$in": project_ids}}))
    projects_by_id = {project["id"]: project for project in projects if project.get("id") is not None}
    tasks_grouped: Dict[str, List[Dict[str, Any]]] = {project_id: [] for project_id in projects_by_id}
    for task in tasks:
        tasks_grouped.setdefault(task.get("project_id"), []).append(task)

    return [
        serialize_project(
            project,
            employees_by_id,
            [
                serialize_task(task, employees_by_id, projects_by_id)
                for task in tasks_grouped.get(project.get("id"), [])
            ],
        )
        for project in projects
    ]


@app.post("/api/projects/", status_code=201)
def create_project(
    payload: ProjectPayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    require_admin(current_user)
    project_doc = {
        "id": next_legacy_id(projects_collection),
        "title": payload.title,
        "description": payload.description,
        "deadline": payload.deadline,
        "members": [parse_public_int_id(member_id, "member") for member_id in payload.members],
        "status": payload.status,
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }
    result = projects_collection.insert_one(project_doc)
    project_doc["_id"] = result.inserted_id
    employees_by_id = load_employees_by_id()
    return serialize_project(project_doc, employees_by_id, [])


def get_project_or_404(project_id: str) -> Dict[str, Any]:
    project = projects_collection.find_one({"id": parse_public_int_id(project_id, "project")})
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@app.get("/api/projects/{project_id}/")
def get_project(
    project_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    del current_user
    project = get_project_or_404(project_id)
    employees_by_id = load_employees_by_id()
    projects_by_id = {project["id"]: project}
    tasks = list(tasks_collection.find({"project_id": project["id"]}))
    return serialize_project(
        project,
        employees_by_id,
        [serialize_task(task, employees_by_id, projects_by_id) for task in tasks],
    )


@app.put("/api/projects/{project_id}/")
@app.patch("/api/projects/{project_id}/")
def update_project(
    project_id: str,
    payload: ProjectPayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    require_admin(current_user)
    project = get_project_or_404(project_id)
    updates = {
        "title": payload.title,
        "description": payload.description,
        "deadline": payload.deadline,
        "members": [parse_public_int_id(member_id, "member") for member_id in payload.members],
        "status": payload.status,
        "updated_at": datetime.utcnow(),
    }
    projects_collection.update_one({"id": project["id"]}, {"$set": updates})
    project.update(updates)
    employees_by_id = load_employees_by_id()
    tasks = list(tasks_collection.find({"project_id": project["id"]}))
    projects_by_id = {project["id"]: project}
    return serialize_project(
        project,
        employees_by_id,
        [serialize_task(task, employees_by_id, projects_by_id) for task in tasks],
    )


@app.delete("/api/projects/{project_id}/", status_code=204)
def delete_project(
    project_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Response:
    require_admin(current_user)
    project = get_project_or_404(project_id)
    projects_collection.delete_one({"id": project["id"]})
    tasks_collection.delete_many({"project_id": project["id"]})
    return Response(status_code=204)


@app.get("/api/tasks/")
def list_tasks(current_user: Dict[str, Any] = Depends(get_current_user)) -> List[Dict[str, Any]]:
    employees_by_id = load_employees_by_id()
    projects_by_id = load_projects_by_id()
    own_employee = get_employee_for_user(current_user)
    if current_user.get("role") == "admin":
        query = {}
    elif own_employee:
        query = {"assigned_to_id": own_employee["id"]}
    else:
        query = {"_id": None}
    tasks = tasks_collection.find(query)
    return [serialize_task(task, employees_by_id, projects_by_id) for task in tasks]


@app.post("/api/tasks/", status_code=201)
def create_task(
    payload: TaskCreatePayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    require_admin(current_user)
    assigned_by = get_employee_for_user(current_user)
    task_doc = {
        "id": next_legacy_id(tasks_collection),
        "title": payload.title,
        "description": payload.description,
        "assigned_to_id": parse_public_int_id(payload.assigned_to, "assigned_to"),
        "assigned_by_id": assigned_by["id"] if assigned_by else None,
        "project_id": parse_public_int_id(payload.project, "project"),
        "priority": payload.priority,
        "deadline": payload.deadline,
        "status": payload.status,
        "checklist": [item.dict() for item in payload.checklist],
        "completion_notes": payload.completion_notes,
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }
    result = tasks_collection.insert_one(task_doc)
    task_doc["_id"] = result.inserted_id
    employees_by_id = load_employees_by_id()
    projects_by_id = load_projects_by_id()
    return serialize_task(task_doc, employees_by_id, projects_by_id)


def get_task_or_404(task_id: str) -> Dict[str, Any]:
    task = tasks_collection.find_one({"id": parse_public_int_id(task_id, "task")})
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@app.get("/api/tasks/{task_id}/")
def get_task(
    task_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    task = get_task_or_404(task_id)
    if current_user.get("role") != "admin":
        own_employee = get_employee_for_user(current_user)
        if not own_employee or task.get("assigned_to_id") != own_employee.get("id"):
            raise HTTPException(status_code=404, detail="Task not found")
    employees_by_id = load_employees_by_id()
    projects_by_id = load_projects_by_id()
    return serialize_task(task, employees_by_id, projects_by_id)


@app.patch("/api/tasks/{task_id}/")
def patch_task(
    task_id: str,
    payload: TaskPatchPayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    task = get_task_or_404(task_id)
    own_employee = get_employee_for_user(current_user)
    if current_user.get("role") != "admin":
        if not own_employee or task.get("assigned_to_id") != own_employee.get("id"):
            raise HTTPException(status_code=404, detail="Task not found")

    updates = payload.dict(exclude_unset=True)
    if "assigned_to" in updates and updates["assigned_to"] is not None:
        updates["assigned_to_id"] = parse_public_int_id(updates.pop("assigned_to"), "assigned_to")
    if "project" in updates and updates["project"] is not None:
        updates["project_id"] = parse_public_int_id(updates.pop("project"), "project")
    if "checklist" in updates and updates["checklist"] is not None:
        updates["checklist"] = [
            item if isinstance(item, dict) else item.dict()
            for item in updates["checklist"]
        ]
    updates["updated_at"] = datetime.utcnow()

    tasks_collection.update_one({"id": task["id"]}, {"$set": updates})
    task.update(updates)
    employees_by_id = load_employees_by_id()
    projects_by_id = load_projects_by_id()
    return serialize_task(task, employees_by_id, projects_by_id)


@app.patch("/api/tasks/{task_id}/update_status/")
def update_task_status(
    task_id: str,
    payload: TaskStatusPayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, str]:
    patch_task(task_id, TaskPatchPayload(status=payload.status), current_user)
    return {"status": "status updated"}


@app.patch("/api/tasks/{task_id}/update_checklist/")
def update_task_checklist(
    task_id: str,
    payload: TaskChecklistPayload,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, str]:
    patch_task(task_id, TaskPatchPayload(checklist=payload.checklist), current_user)
    return {"status": "checklist updated"}


app.mount("/static", StaticFiles(directory=STATIC_DIR, check_dir=False), name="static")


ROOT_ASSETS = {"favicon.ico", "logo192.png", "logo512.png", "manifest.json", "robots.txt"}


@app.get("/")
def serve_root():
    index_path = REACT_BUILD_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    raise HTTPException(status_code=404, detail="Frontend build not found")


@app.get("/{path:path}")
def serve_frontend(path: str):
    if path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not found")

    if path in ROOT_ASSETS:
        asset_path = REACT_BUILD_DIR / path
        if asset_path.exists():
            return FileResponse(asset_path)

    file_path = REACT_BUILD_DIR / path
    if path and file_path.exists() and file_path.is_file():
        return FileResponse(file_path)

    index_path = REACT_BUILD_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    raise HTTPException(status_code=404, detail="Frontend build not found")
