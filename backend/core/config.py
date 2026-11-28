import os


def required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


DATABASE_URL = required("DATABASE_URL")
REDIS_URL = required("REDIS_URL")
PROJECT_ID = required("PROJECT_ID")
JWT_SECRET = required("JWT_SECRET")
if len(JWT_SECRET) < 32:
    raise RuntimeError("JWT_SECRET requires at least 32 characters")
SEED_DEMO = os.environ.get("SEED_DEMO", "").lower() == "true"
WORKER_KEY = f"{PROJECT_ID}:worker:heartbeat"

# 自适应序贯诊断的置信阈值：后验顶到该值即给诊断建议；
# 剩余图案的最高期望信息增益低于该值（nats）则不再排队扫测，提前交人工。
ADAPTIVE_CONFIDENCE = float(os.environ.get("ADAPTIVE_CONFIDENCE", "0.85"))
ADAPTIVE_MIN_GAIN = float(os.environ.get("ADAPTIVE_MIN_GAIN", "0.02"))
