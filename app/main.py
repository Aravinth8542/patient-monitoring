from datetime import datetime
from fastapi import FastAPI, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from app.admission import RequestAdmission
from app.clinician_profile import ClinicianProfile
from app.config import settings
from app.clock import get_current_time
from app.routers.ingestion import router as ingestion_router
from app.routers.staff import router as staff_router
from app.routers.patients import router as patients_router
from app.routers.audit import router as audit_router

from app.routers.alerts import router as alerts_router
from app.routers.aggregates import router as aggregates_router
from app.routers.fhir import router as fhir_router

app = FastAPI(
    title="Patient Monitoring API",
    description="Backend API for remote patient monitoring",
    version="1.0.0"
)

app.add_middleware(RequestAdmission, capacity=settings.runtime_pool_size + settings.runtime_max_overflow)

app.add_middleware(ClinicianProfile)

@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    # Do not echo raw input, custom validator messages or context values.
    return JSONResponse(status_code=422, content={"detail": "request_validation_failed"})


@app.exception_handler(PoolTimeoutError)
async def database_pool_exhausted(request: Request, exc: PoolTimeoutError):
    return JSONResponse(
        status_code=503,
        content={"detail": "database_busy"},
        headers={"Retry-After": "1"},
    )


app.include_router(ingestion_router)
app.include_router(staff_router)
app.include_router(patients_router)
app.include_router(audit_router)
app.include_router(alerts_router)
app.include_router(aggregates_router)
app.include_router(fhir_router)

@app.get("/health")
def health_check(_now: datetime = Depends(get_current_time)):
    return {"status": "healthy"}

@app.get("/")
def root(_now: datetime = Depends(get_current_time)):
    return {
        "message": "Patient Monitoring API",
        "version": "1.0.0"
    }