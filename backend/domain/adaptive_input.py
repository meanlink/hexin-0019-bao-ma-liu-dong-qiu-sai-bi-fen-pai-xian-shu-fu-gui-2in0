from pydantic import BaseModel, ConfigDict, Field

from .signal_input import LampReading


class AdaptiveSessionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    harness_revision: int = Field(ge=1)
    meter_code: str = Field(min_length=3, max_length=30)


class DecisionRequest(BaseModel):
    # 调用方持有的读数版本；与库内不一致会被拒绝，防止在过期读数上做决定。
    reading_revision: int = Field(ge=0)


class ReadingAndDecision(BaseModel):
    """补正读数和领下一步同时提交。

    reading 落库（必要时作为补正提升 reading_revision）后，再按当前版本做决定；
    因此“补正先落定就按新读数判”由同一事务内的执行顺序保证。版本号由服务端
    在读数落定后回填，客户端无需提供。
    """

    reading: LampReading
