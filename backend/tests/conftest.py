import os

# 测试不连真实数据库/Redis，但 core.config 在导入期要求这些变量存在。
os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:5432/x")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("PROJECT_ID", "hexin-0019")
os.environ.setdefault("JWT_SECRET", "local-test-secret-0123456789abcdefghijklmnop")
