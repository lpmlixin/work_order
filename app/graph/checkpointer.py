"""PostgresSaver：读写官方 4 表 checkpoints / checkpoint_writes /
checkpoint_blobs / checkpoint_migrations。

纪律：
- setup() 幂等，应用启动调一次即可；
- 所有 invoke/stream 必须写在 from_conn_string 的 with 块内部，
  块一退出连接就归还，之后调用 get_state 会 connection closed。
"""
from app.config import settings
from langgraph.checkpoint.postgres import PostgresSaver


def make_saver() -> PostgresSaver:
    return PostgresSaver.from_conn_string(settings.checkpoint_database_url)


def setup_checkpointer() -> None:
    with make_saver() as saver:
        saver.setup()
