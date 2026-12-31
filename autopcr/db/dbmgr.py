import os, json, re
from typing import Dict, Pattern, Tuple
from ..constants import CACHE_DIR, DATA_DIR
from ..model.error import DatabaseUpdateError
from .assetmgr import assetmgr
from .models import ClanBattlePeriod, QuestDatum, UnitDatum
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from ..util.logger import instance as logger

# rainbow 表项中指向真实表名的特殊键
TABLE_NAME_KEY = "--table_name"

# 哈希名的形态：表名 = 'v1_' + sha256 十六进制，列名 = sha256 十六进制
HASHED_NAME = re.compile(r"(?:v1_)?[0-9a-f]{64}")

class dbmgr:
    def __init__(self):
        self.ver = None
        self._dbpath = None
        self._engine = None
        self.update_error = None

    async def update_db(self, mgr: assetmgr):
        ver = mgr.ver
        path = os.path.join(CACHE_DIR, 'db', f'{ver}.db')
        engine = None
        try:
            if not os.path.exists(path):
                await self._download_db(mgr, path)
            engine = create_engine(f'sqlite:///{path}')
            self.unhash(engine)
            # 部分名称缺失时 unhash 仍可能返回，确认启动和任务需要的核心表可读。
            with engine.connect() as conn:
                for model in (ClanBattlePeriod, QuestDatum, UnitDatum):
                    conn.execute(select(model).limit(0)).close()
        except Exception as error:
            message = f'数据库更新错误（版本 {ver}），详情见 log/autopcr.log。'
            if engine is not None:
                engine.dispose()
                message += (
                    '彩虹表 data/rainbow.json 可能需要更新。'
                    f'若彩虹表已更新但仍报错，请停止服务，删除 cache/db/{ver}.db 后重启。'
                )
            self.update_error = message
            logger.exception('%s 缓存路径 %s', message, path)
            raise DatabaseUpdateError(message) from error

        if self._engine is not None:
            self._engine.dispose()
        self._engine = engine
        self._dbpath = path
        self.ver = ver
        self.update_error = None
        logger.info(f'db version {ver} ready')

    async def _download_db(self, mgr: assetmgr, path: str):
        data = await mgr.db()
        # 临时文件使用 .tmp 后缀，下载未完成时不会被 db_start 当成可用版本。
        tmppath = f'{path}.{os.getpid()}.tmp'
        try:
            with open(tmppath, 'wb') as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmppath, path)
        except OSError:
            if not os.path.exists(path):
                raise
            logger.warning(f'db version {mgr.ver} was provided by another process')
        finally:
            if os.path.exists(tmppath):
                os.remove(tmppath)

    def session(self) -> Session:
        return Session(self._engine)

    @staticmethod
    def _build_replacer(rainbow: dict) -> Tuple[Dict[str, str], Pattern]:
        # 表名与列名可以合并进同一个映射：哈希名全局唯一
        mapping: Dict[str, str] = {}
        for hashed_table, cols in rainbow.items():
            intact_table = cols.get(TABLE_NAME_KEY)
            if intact_table:
                mapping[hashed_table] = intact_table
            for hashed_col, intact_col in cols.items():
                if hashed_col != TABLE_NAME_KEY:
                    mapping[hashed_col] = intact_col
        mapping = {hashed: intact for hashed, intact in mapping.items() if hashed != intact}

        # 定长正则扫描 + 查表比上万个字面量拼成的 alternation 快两个数量级，形态不符则退回后者
        if all(HASHED_NAME.fullmatch(hashed) for hashed in mapping):
            return mapping, HASHED_NAME
        pattern = "|".join(sorted((re.escape(hashed) for hashed in mapping), key=len, reverse=True))
        return mapping, re.compile(pattern)

    def unhash(self, engine):
        rainbow_json = os.path.join(DATA_DIR, 'rainbow.json')
        if not os.path.exists(rainbow_json):
            logger.error("找不到彩虹表 %s，请更新 data/rainbow.json。", rainbow_json)
            return

        with open(rainbow_json, 'r') as f:
            mapping, pattern = self._build_replacer(json.load(f))

        def restore(text):
            if not text:
                return text
            return pattern.sub(lambda m: mapping.get(m.group(0), m.group(0)), text)

        logger.info("Start Unhashing DB.")
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            schema_version = conn.exec_driver_sql("PRAGMA schema_version").scalar()
            rows = conn.exec_driver_sql(
                "SELECT rowid, type, name, tbl_name, sql FROM sqlite_master"
            ).fetchall()

            # 只改 schema 文本，不搬运数据行，故索引、触发器、视图原样保留；
            # rainbow 未覆盖的表/列不在映射里，自然保持原名
            updates = []
            renamed_tables = 0
            unresolved_tables = 0
            for rowid, type_, name, tbl_name, sql in rows:
                restored = (restore(name), restore(tbl_name), restore(sql))
                if type_ == 'table' and HASHED_NAME.fullmatch(restored[0]):
                    unresolved_tables += 1
                if restored == (name, tbl_name, sql):
                    continue
                updates.append((*restored, rowid))
                if type_ == 'table' and restored[0] != name:
                    renamed_tables += 1

            if unresolved_tables:
                logger.warning("有 %d 张表未能还原，彩虹表 data/rainbow.json 可能需要更新。", unresolved_tables)

            if not updates:
                logger.info("DB is already unhashed, nothing to do.")
                return

            try:
                conn.exec_driver_sql("PRAGMA writable_schema=ON")
                conn.exec_driver_sql("BEGIN")
                conn.exec_driver_sql(
                    "UPDATE sqlite_master SET name=?, tbl_name=?, sql=? WHERE rowid=?", updates
                )
                conn.exec_driver_sql("COMMIT")
                # 直改 sqlite_master 不会更新库头的 schema cookie，手动 +1 让后续连接重载 schema
                conn.exec_driver_sql(f"PRAGMA schema_version={schema_version + 1}")
                # RESET 让当前连接立刻重载，需要 SQLite >= 3.32，老版本报错也无妨
                try:
                    conn.exec_driver_sql("PRAGMA writable_schema=RESET")
                except Exception:
                    pass
            finally:
                conn.exec_driver_sql("PRAGMA writable_schema=OFF")

            # sqlite_stat1 里记的还是旧哈希名，统计已失效，按真实名重建
            conn.exec_driver_sql("ANALYZE")

        # 连接池里可能还留着 schema 已过期的连接
        engine.dispose()
        logger.info(f"Unhashing complete, {renamed_tables} tables restored.")


instance = dbmgr()
