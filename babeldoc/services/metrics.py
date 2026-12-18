"""翻译指标统计服务 —— 轻量 SQLite 持久化"""
"""
为什么逻辑混乱，问傻逼前端，不走设计，看到一个变量要一个接口。
"""

import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tracemalloc import start
from typing import Optional

from openpyxl import Workbook

from babeldoc.app_devs import logger
from babeldoc.utils.util import LangMapping

def _infer_tz_offset_seconds(start_date: Optional[float]) -> int:
    """
    从业务时区零点时间戳反推 UTC offset（秒）。

    约定：start_date 是业务时区某日 00:00:00 的 Unix 时间戳。
    支持 UTC-12 ~ UTC+14，精确到分钟。
    """
    if start_date is None:
        raise ValueError("start_date 不能为空")

    utc_dt = datetime.fromtimestamp(start_date, timezone.utc)

    matches = []

    for offset_minutes in range(-12 * 60, 14 * 60 + 1):
        offset_seconds = offset_minutes * 60
        local_dt = utc_dt + timedelta(seconds=offset_seconds)

        if (
            local_dt.hour == 0
            and local_dt.minute == 0
            and local_dt.second == 0
            and local_dt.microsecond == 0
        ):
            matches.append(offset_seconds)

    if len(matches) == 0:
        raise ValueError(
            f"无法推断业务时区，start_date={start_date}"
        )

    if len(matches) > 1:
        logger.warning(
            f"时区偏移存在歧义，候选值={matches}"
        )
        return matches[0]

    return matches[0]


class MetricsService:
    """翻译指标统计（单例 + 线程安全）"""
    
    _instance: Optional["MetricsService"] = None
    _lock = threading.Lock()
    
    def __init__(self, db_path: str = "metrics.db"):
        self.db_path = Path(db_path)
        self._local = threading.local()
        logger.info(f"MetricsService initialized with db_path: {self.db_path}")
        self._init_db()
    
    @classmethod
    def get_instance(cls, db_path: str = "metrics.db") -> "MetricsService":
        with cls._lock:
            if cls._instance is None:
                logger.info(f"MetricsService instance created with db_path: {db_path}")
                cls._instance = cls(db_path)
            return cls._instance
    
    def _get_conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = sqlite3.connect(str(self.db_path))
            self._local.conn.row_factory = sqlite3.Row
        return self._local.conn
    
    def _init_db(self):
        conn = self._get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS translate_records (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id     TEXT    NOT NULL UNIQUE,
                user_id     TEXT,
                job_id      TEXT,
                task_type   TEXT,           -- 'text' / 'picture' / 'file'
                target_lang TEXT,
                file_name   TEXT,
                status      TEXT    NOT NULL,  -- 'completed' / 'failed'
                duration_ms INTEGER,
                error_msg   TEXT,
                created_at  REAL    NOT NULL,   -- Unix timestamp
                started_at  REAL,
                completed_at REAL,
                created_date TEXT NOT NULL    -- 'YYYY-MM-DD' 便于按日期查询
            )
        """)
        # 兼容旧表：如果已存在但缺少 user_id 字段，补上
        cur = conn.execute("PRAGMA table_info(translate_records)")
        columns = [row[1] for row in cur.fetchall()]
        if "user_id" not in columns:
            conn.execute("ALTER TABLE translate_records ADD COLUMN user_id TEXT")
            logger.info("已为 translate_records 表添加 user_id 字段")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_date ON translate_records(created_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_status ON translate_records(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_user_id ON translate_records(user_id)")
        conn.commit()
    
    # ---------- 写入 ----------
    def record_task(
        self,
        task_id: str,
        job_id: str,
        task_type: str,
        target_lang: str,
        status: str,
        created_at: float,
        file_name: Optional[str] = None,
        started_at: Optional[float] = None,
        completed_at: Optional[float] = None,
        error_msg: Optional[str] = None,
        user_id: Optional[str] = None,
    ):
        duration_ms = None
        if started_at and completed_at:
            duration_ms = int((completed_at - started_at) * 1000)

        conn = self._get_conn()
        conn.execute(
            """INSERT OR REPLACE INTO translate_records
               (task_id, user_id, job_id, task_type, target_lang, file_name, status, duration_ms,
                error_msg, created_at, started_at, completed_at, created_date)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (task_id, user_id, job_id, task_type, target_lang, file_name, status, duration_ms,
             error_msg, created_at, started_at, completed_at,
             datetime.fromtimestamp(created_at).strftime("%Y-%m-%d")),
        )
        conn.commit()
    

    def list_by_date_range(
        self,
        pageNo: int,
        pageSize: int,
        start_date: float,
        end_date: float,
        task_type: Optional[str] = None,
        language: Optional[str] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> dict:
        """
        分页返回日期范围内的翻译记录。

        统一使用 start_date 推断的业务时区：
        - 时间范围筛选使用 Unix 时间戳
        - created_date 使用业务时区转换
        - 支持按 type/语言/状态/用户过滤
        """

        # 1. 参数校验
        if end_date < start_date:
            raise ValueError("end_date 不能早于 start_date")

        if pageNo < 1:
            raise ValueError("pageNo 必须大于等于 1")

        if pageSize < 1:
            raise ValueError("pageSize 必须大于等于 1")

        # 2. 反推业务时区
        tz_offset_seconds = _infer_tz_offset_seconds(start_date)
        tz = timezone(timedelta(seconds=tz_offset_seconds))

        # 3. 构造查询条件
        where_clauses: list[str] = [
            "created_at >= ? AND created_at <= ?"
        ]
        params: list = [start_date, end_date]

        if task_type:
            where_clauses.append("task_type = ? COLLATE NOCASE")
            params.append(task_type)

        if language:
            where_clauses.append("target_lang = ? COLLATE NOCASE")
            params.append(language)

        if status:
            if status == "completed":
                where_clauses.append("status = ? COLLATE NOCASE")
                params.append(status)
            else:
                where_clauses.append("status != ? COLLATE NOCASE")
                params.append("completed")

        if user_id:
            where_clauses.append("user_id = ? COLLATE NOCASE")
            params.append(user_id)

        where_sql = "WHERE " + " AND ".join(where_clauses)

        # 4. 获取总记录数
        conn = self._get_conn()

        total = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM translate_records
            {where_sql}
            """,
            params,
        ).fetchone()[0]

        # 5. 分页查询
        offset = (pageNo - 1) * pageSize

        records = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT *
                FROM translate_records
                {where_sql}
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
                """,
                params + [pageSize, offset],
            ).fetchall()
        ]

        # 6. 使用业务时区转换 created_date
        for row in records:
            row["created_date"] = datetime.fromtimestamp(
                row["created_at"],
                tz=tz,
            ).strftime("%Y-%m-%d %H:%M:%S")

        return {
            "pageNo": pageNo,
            "pageSize": pageSize,
            "total": total,
            "list": records,
        }

    # 导出表头
    EXCEL_HEADERS = [
        "task_id", "job_id", "task_type", "target_lang", "file_name", "status",
        "duration_ms", "error_msg", "created_at", "started_at", "completed_at",
    ]

    def export_to_excel(
        self,
        start_date: float,
        end_date: float,
        task_type: Optional[str] = None,
        language: Optional[str] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> bytes:
        """导出日期范围内的翻译记录为 xlsx 文件（全量，不分页），返回 bytes"""
        where_clauses: list[str] = ["created_at BETWEEN ? AND ?"]
        params: list = [start_date, end_date]
        if task_type:
            where_clauses.append("task_type = ? COLLATE NOCASE")
            params.append(task_type)
        if language:
            where_clauses.append("target_lang = ? COLLATE NOCASE")
            params.append(language)
        if status:
            where_clauses.append("status = ? COLLATE NOCASE")
            params.append(status)
        if user_id:
            where_clauses.append("user_id = ? COLLATE NOCASE")
            params.append(user_id)
        where_sql = "WHERE " + " AND ".join(where_clauses)

        rows = self._get_conn().execute(
            f"SELECT * FROM translate_records {where_sql} ORDER BY created_at DESC",
            params,
        ).fetchall()

        wb = Workbook()
        ws = wb.active
        ws.title = "translate_records"
        ws.append(self.EXCEL_HEADERS)
        for row in rows:
            ws.append([row[h] for h in self.EXCEL_HEADERS])

        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return buf.getvalue()
    

    def count_all(
        self,
        start_date: Optional[float] = None,
        end_date: Optional[float] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> dict:
        """
        一次返回：
        总次数 + 各 type + 平均时长 + 各语言次数 + 每日次数。

        daily:
        - 根据 start_date 反推业务时区
        - 按业务时区生成连续日期
        - 缺失日期补 0
        """

        where_clauses: list[str] = []
        params: list = []

        # 1. 时间范围
        if start_date is not None and end_date is not None:
            if end_date < start_date:
                raise ValueError("end_date 不能早于 start_date")

            where_clauses.append("created_at >= ? AND created_at <= ?")
            params.extend([start_date, end_date])

        elif start_date is not None or end_date is not None:
            raise ValueError("start_date 和 end_date 必须同时提供")

        if status:
            where_clauses.append("status = ? COLLATE NOCASE")
            params.append(status)

        if user_id:
            where_clauses.append("user_id = ? COLLATE NOCASE")
            params.append(user_id)

        where_sql = (
            "WHERE " + " AND ".join(where_clauses)
            if where_clauses else ""
        )

        conn = self._get_conn()

        # 2. 总次数
        total = conn.execute(
            f"SELECT COUNT(*) FROM translate_records {where_sql}",
            params,
        ).fetchone()[0]

        # 3. 各 type 次数
        type_rows = conn.execute(
            f"""
            SELECT UPPER(task_type) AS k, COUNT(*) AS cnt
            FROM translate_records
            {where_sql}
            GROUP BY task_type
            """,
            params,
        ).fetchall()

        type_map = {r["k"]: r["cnt"] for r in type_rows}

        text_cnt = type_map.get("TEXT", 0)
        file_cnt = type_map.get("FILE", 0)
        picture_cnt = type_map.get("PICTURE", 0)

        # 4. 平均时长
        avg_where = (
            where_sql + " AND duration_ms IS NOT NULL"
            if where_sql else "WHERE duration_ms IS NOT NULL"
        )

        avg_row = conn.execute(
            f"""
            SELECT AVG(duration_ms) AS avg_ms
            FROM translate_records
            {avg_where}
            """,
            params,
        ).fetchone()

        avg_duration = (
            int(avg_row["avg_ms"])
            if avg_row["avg_ms"] is not None else 0
        )

        # 5. 各语言次数
        lang_rows = conn.execute(
            f"""
            SELECT target_lang, COUNT(*) AS cnt
            FROM translate_records
            {where_sql}
            GROUP BY target_lang
            """,
            params,
        ).fetchall()

        lang_map = {r["target_lang"]: r["cnt"] for r in lang_rows}

        lang_children = [
            {"key": code, "value": lang_map.get(code, 0)}
            for code in LangMapping.MAP
        ]

        # 6. 每日次数
        daily_children = []

        if start_date is not None and end_date is not None:

            # 6.1 反推业务时区
            tz_offset_seconds = _infer_tz_offset_seconds(start_date)

            tz = timezone(timedelta(seconds=tz_offset_seconds))
            offset_expr = f"{tz_offset_seconds:+d} seconds"

            # 6.2 转换为业务时区日期
            start_local_date = datetime.fromtimestamp(
                start_date, tz
            ).date()

            end_local_date = datetime.fromtimestamp(
                end_date, tz
            ).date()

            # 6.3 生成完整日期列表
            span_days = (end_local_date - start_local_date).days + 1

            date_list = [
                (start_local_date + timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(span_days)
            ]

            # 6.4 按业务时区进行 SQLite 日期分组
            date_expr = "date(created_at, 'unixepoch', ?)"

            daily_sql = f"""
                SELECT
                    {date_expr} AS k,
                    COUNT(*) AS cnt
                FROM translate_records
                {where_sql}
                GROUP BY k
                ORDER BY k
            """

            # offset_expr 是 SQL 第一个占位符
            daily_params = [offset_expr] + params

            daily_rows = conn.execute(
                daily_sql,
                daily_params,
            ).fetchall()

            daily_map = {
                r["k"]: r["cnt"]
                for r in daily_rows
            }

            # 6.5 补全缺失日期
            daily_children = [
                {
                    "key": date,
                    "value": daily_map.get(date, 0),
                }
                for date in date_list
            ]

        return {
            "list": [
                {"key": "total", "value": total},
                {"key": "dynamic", "value": text_cnt},
                {"key": "attachment", "value": file_cnt},
                {"key": "screenshot", "value": picture_cnt},
                {"key": "avgDuration", "value": avg_duration},
                {"key": "language", "value": total, "children": lang_children},
                {"key": "daily", "value": total, "children": daily_children},
            ]
        }


    def group_by_target_lang(
        self,
        target_lang: Optional[str] = None,
        start_date: Optional[float] = None,
        end_date: Optional[float] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> list[dict]:
        """按目标语言分组统计翻译次数；传 target_lang 只返回指定语言的次数"""
        sql = (
            "SELECT target_lang, COUNT(*) AS cnt "
            "FROM translate_records WHERE 1=1"
        )
        params: list = []
        if target_lang:
            sql += " AND target_lang = ? COLLATE NOCASE"
            params.append(target_lang)
        if start_date and end_date:
            sql += " AND created_at BETWEEN ? AND ?"
            params += [start_date, end_date]
        if status:
            sql += " AND status = ? COLLATE NOCASE"
            params.append(status)
        if user_id:
            sql += " AND user_id = ? COLLATE NOCASE"
            params.append(user_id)
        sql += " GROUP BY target_lang ORDER BY cnt DESC"
        return [dict(r) for r in self._get_conn().execute(sql, params).fetchall()]

    def group_by_task_type(
        self,
        task_type: Optional[str] = None,
        start_date: Optional[float] = None,
        end_date: Optional[float] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> list[dict]:
        """按任务类型（text/picture/file）分组统计翻译次数；传 task_type 只返回指定类型的次数"""
        sql = (
            "SELECT task_type, COUNT(*) AS cnt "
            "FROM translate_records WHERE 1=1"
        )
        params: list = []
        if task_type:
            sql += " AND task_type = ? COLLATE NOCASE"
            params.append(task_type)
        if start_date and end_date:
            sql += " AND created_at BETWEEN ? AND ?"
            params += [start_date, end_date]
        if status:
            sql += " AND status = ? COLLATE NOCASE"
            params.append(status)
        if user_id:
            sql += " AND user_id = ? COLLATE NOCASE"
            params.append(user_id)
        sql += " GROUP BY task_type ORDER BY cnt DESC"
        return [dict(r) for r in self._get_conn().execute(sql, params).fetchall()]

    def interface2(
        self,
        start_date: float,
        end_date: float,
        user_id: str|None = None,
    ) -> dict:
        """概览：总次数 + 成功/失败占比(%) + 平均耗时(ms)"""
        where_clauses: list[str] = ["created_at BETWEEN ? AND ?"]
        params: list = [start_date, end_date]
        if user_id:
            where_clauses.append("user_id = ? COLLATE NOCASE")
            params.append(user_id)
        where_sql = "WHERE " + " AND ".join(where_clauses)

        conn = self._get_conn()

        total = conn.execute(
            f"SELECT COUNT(*) FROM translate_records {where_sql}", params
        ).fetchone()[0]

        completed = conn.execute(
            f"SELECT COUNT(*) FROM translate_records {where_sql} AND status = 'completed'",
            params,
        ).fetchone()[0]

        failed = conn.execute(
            f"SELECT COUNT(*) FROM translate_records {where_sql} AND status = 'failed'",
            params,
        ).fetchone()[0]

        avg_row = conn.execute(
            f"SELECT AVG(duration_ms) AS avg_ms FROM translate_records {where_sql} AND duration_ms IS NOT NULL",
            params,
        ).fetchone()
        avg_duration = int(avg_row["avg_ms"]) if avg_row["avg_ms"] is not None else 0

        completed_rate = round(completed / total * 100, 2) if total > 0 else 0.0
        failed_rate = round(failed / total * 100, 2) if total > 0 else 0.0

        return {
            "total": total,
            "completed_rate": completed_rate,
            "failed_rate": 100 - completed_rate,
            "avg_duration": avg_duration,
        }

    def interface1(
        self,
        start_date: float,
        end_date: float,
        user_id: str | None = None,
    ) -> dict:
        """
        返回 start_date 到 end_date 区间内每日翻译调用量。

        参数：
            start_date: 业务时区当天 00:00:00 的 Unix 时间戳
            end_date: 业务时区最后一天 23:59:59 的 Unix 时间戳
            user_id: 用户 ID，可选

        返回：
            {
                "date": ["2026-11-24", ..., "2026-12-07"],
                "count": [10, 20, ..., 5]
            }
        """

        if end_date < start_date:
            raise ValueError("end_date 不能早于 start_date")

        # 1. 反推业务时区
        tz_offset_seconds = _infer_tz_offset_seconds(start_date)

        tz = timezone(timedelta(seconds=tz_offset_seconds))

        offset_expr = f"{tz_offset_seconds:+d} seconds"


        # 2. 转换为业务时区日期
        start_local_date = datetime.fromtimestamp(
            start_date, tz
        ).date()

        end_local_date = datetime.fromtimestamp(
            end_date, tz
        ).date()

        # 3. 生成完整日期列表，包含首尾日期
        span_days = (end_local_date - start_local_date).days + 1

        date_list = [
            (start_local_date + timedelta(days=i)).strftime("%Y-%m-%d")
            for i in range(span_days)
        ]
        # 4. SQLite 按业务时区进行日期分组
        date_expr = "date(created_at, 'unixepoch', ?)"

        sql = f"""
            SELECT
                {date_expr} AS d,
                COUNT(*) AS cnt
            FROM translate_records
            WHERE created_at >= ?
            AND created_at <= ?
        """

        params = [
            offset_expr,
            start_date,
            end_date,
        ]

        if user_id:
            sql += " AND user_id = ? COLLATE NOCASE"
            params.append(user_id)

        sql += """
            GROUP BY d
            ORDER BY d
        """

        # 5. 执行查询
        conn = self._get_conn()

        rows = conn.execute(sql, params).fetchall()

        # 6. 构建日期-调用量映射
        cnt_map = {
            row["d"]: row["cnt"]
            for row in rows
        }

        # 7. 补全缺失日期
        count_list = [
            cnt_map.get(date, 0)
            for date in date_list
        ]

        result = {
            "date": date_list,
            "count": count_list,
        }

        return result

    def interface3(self, start_date: float, end_date: float, user_id: str|None = None) -> dict:
        if user_id:
            rows = self._get_conn().execute(
                "SELECT target_lang, COUNT(*) AS cnt FROM translate_records "
                "WHERE created_at BETWEEN ? AND ? AND user_id = ? COLLATE NOCASE GROUP BY target_lang",
                [start_date, end_date, user_id],
            ).fetchall()
        else:
            rows = self._get_conn().execute(
                "SELECT target_lang, COUNT(*) AS cnt FROM translate_records "
                "WHERE created_at BETWEEN ? AND ? GROUP BY target_lang",
                [start_date, end_date],
            ).fetchall()
        lang_map = {r["target_lang"]: r["cnt"] for r in rows}
        languages = [
            {"name": LangMapping.MAP[code], "value": lang_map.get(code, 0)}
            for code in LangMapping.MAP
        ]
        return {
            "name": [r["name"] for r in languages],
            "count": [r["value"] for r in languages],
            }

    def get_completed(
            self,
            file_name: Optional[str] = None,
            status: Optional[str] = None,
            user_id: Optional[str] = None,
        ) -> list[dict]:
        """根据 file_name（前缀模糊匹配 startswith）、status、user_id 查询翻译记录"""
        sql = "SELECT * FROM translate_records WHERE 1=1"
        params: list = []

        if file_name:
            name = file_name.strip()
            if name.startswith("截图"):
                sql += " AND task_type = ? COLLATE NOCASE"
                params.append("picture")
            elif name.startswith("文本"):
                sql += " AND task_type = ? COLLATE NOCASE"
                params.append("text")
            else:
                # startswith：以传入内容开头，后面任意字符
                sql += " AND file_name LIKE '%' || ? || '%' COLLATE NOCASE"
                params.append(name)

        if status:
            sql += " AND status = ? COLLATE NOCASE"
            params.append(status)

        if user_id:
            sql += " AND user_id = ? COLLATE NOCASE"
            params.append(user_id)

        sql += " ORDER BY completed_at DESC"
        rows = self._get_conn().execute(sql, params).fetchall()
        return [dict(r) for r in rows]