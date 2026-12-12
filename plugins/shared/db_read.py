"""db-read 契约桥的裸名导入路径——单一真源 = ``agentos_plugin_sdk.db_read``。

本模块 re-export 同一对象集，只服务共享根裸名导入的既有消费方（测试件自举）；
生产消费方一律走 ``_root_api`` 显式出口（E2 闸）。
"""

from agentos_plugin_sdk.db_read import (
    DbReadQueryError,
    db_read_query,
    unwrap_db_read_envelope,
)

__all__ = ["DbReadQueryError", "db_read_query", "unwrap_db_read_envelope"]
