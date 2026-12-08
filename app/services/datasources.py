"""Business SQLite files and their server-controlled schema allowlists."""

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path

from app.core.errors import ServiceError

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
DEFAULT_DATASOURCE = "ecommerce_db"


@dataclass(frozen=True)
class DataSource:
    database: Path
    catalog: Path


DATASOURCES = {
    DEFAULT_DATASOURCE: DataSource(DATA_DIR / "ecommerce.db", DATA_DIR / "schema_catalog.json"),
}


def get_datasource(datasource_id: str) -> DataSource:
    source = DATASOURCES.get(datasource_id)
    if source is None:
        raise ServiceError("FORBIDDEN_DATASOURCE", "该数据源未配置访问权限。")
    if datasource_id == DEFAULT_DATASOURCE:
        return DataSource(
            Path(os.environ.get("TEXT2SQL_DB_PATH") or source.database),
            Path(os.environ.get("TEXT2SQL_CATALOG_PATH") or source.catalog),
        )
    return source


@dataclass(frozen=True)
class Catalog:
    data: dict
    allowed_columns: dict[str, frozenset[str]]
    version: str


@lru_cache(maxsize=16)
def _read_catalog(path: Path, mtime_ns: int, size: int) -> Catalog:
    raw = path.read_bytes()
    content = json.loads(raw)
    columns = {
        table["table_name"].casefold(): frozenset(
            column["column_name"].casefold() for column in table["columns"]
        )
        for table in content["tables"]
    }
    return Catalog(content, columns, hashlib.sha256(raw).hexdigest())


def load_catalog(datasource_id: str) -> Catalog:
    path = get_datasource(datasource_id).catalog
    try:
        stat = path.stat()
        catalog = _read_catalog(path, stat.st_mtime_ns, stat.st_size)
        if catalog.data["datasource_id"] == datasource_id:
            return catalog
    except (OSError, KeyError, TypeError, ValueError):
        pass
    raise ServiceError("DATASOURCE_UNAVAILABLE", "数据源的 Schema 配置不可用。")
