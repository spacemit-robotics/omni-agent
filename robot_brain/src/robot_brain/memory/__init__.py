"""记忆：本地 SQLite，一个专用线程独占连接；事件循环写不等、读带超时。见 ADR-0008。

- 写（record / save_task / planner_saw）：放进队列就返回。队列满了丢掉这条、记告警，不阻塞；
  唤醒即停、取消、续租不等记忆：不读，最多放一条进队列。
- 读（query / unsent）：在线程里查，事件循环最多等 timeout_s，超时抛 MemoryUnavailable。
- 看到的（keep_frame）：画面从 runtime 的临时目录拷进状态目录的 frames/，记一条 seen，引用改成拷过来的文件；
  拷文件也在线程里做。和记录一起按 keep_days 清。
- 线程按先后顺序处理队列，读一定看得到之前排进去的写。
- 没配路径、文件打不开、磁盘满：退到内存里的库，这次开机照常记、照常查，重启就没了。
  文件坏了（不是 SQLite 库）就改名留着（memory.db.broken-时间），另开一个新文件。

表：
- records：做过的、听到的、说过的，一行一条，只追加。planner=1 的是慢脑会话里没有的，随下一次 plan 带过去。
- tasks：任务记录的快照（ADR-0004「任务记录」第 1 条），重启后还在；上次没结束的任务，启动时记作结果未知。
- meta：慢脑已经收到的 records 游标（planner_cursor）。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import datetime
import json
import logging
import queue
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from robot_brain.component import Component
from robot_brain.tasks import FINAL

log = logging.getLogger(__name__)

KINDS = ("heard", "said", "task", "action", "seen")   # 听到的、说出去的、任务状态、动作、看到的（画面引用）
MAX_LIMIT = 50
TRIM_EVERY_S = 3600.0   # 跑着的时候隔多久按 keep_days 清一次（启动时也清）

_SCHEMA = """
create table if not exists records(
    id integer primary key,
    t real not null,
    kind text not null,
    source text not null,
    task text,
    planner integer not null default 0,
    text text not null,
    data text not null
);
create index if not exists records_t on records(t);
create index if not exists records_task on records(task);
create table if not exists tasks(task_id text primary key, state text not null, t real not null, data text not null);
create table if not exists meta(key text primary key, value text not null);
"""
_CURSOR = "planner_cursor"
_STOP = object()


@dataclass
class MemoryConfig:
    path: str = ""                 # SQLite 文件；空 = 只在内存里（测试、没配状态目录）
    keep_days: float = 30.0        # records 留多少天（deploy 的 [core.memory]）
    timeout_s: float = 0.5         # 一次查询最多等多久（初值，待实测）
    open_timeout_s: float = 2.0    # 启动时最多等多久打开文件；超了先往下启动，写照样排队
    queue_size: int = 2000
    max_events: int = 40           # 一次 plan 最多带几件慢脑不知道的事，更早的只说还有几件


class MemoryUnavailable(Exception):
    """记忆这会儿查不了：超时、忙不过来或者库出错。"""


def iso(t: float) -> str:
    return datetime.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


def parse_time(value: str) -> float:
    """RFC 3339 → 时间戳；没带时区按本机时区。"""
    try:
        when = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"时间 {value!r} 不是 RFC 3339") from None
    if when.tzinfo is None:
        when = when.astimezone()
    return when.timestamp()


def _text(data: dict[str, Any]) -> str:
    """按关键词查的那一列：原话、说的话、能力名、结果和说明拼起来。"""
    utt = data.get("utterance") or {}
    parts = [utt.get("text") if isinstance(utt, dict) else None]
    parts += [data.get(k) for k in ("text", "title", "capability_id", "state", "code", "message", "question")]
    return " ".join(str(p) for p in parts if p)


def _settle(fut: concurrent.futures.Future[Any], result: Any = None, error: BaseException | None = None) -> None:
    try:
        if error is not None:
            fut.set_exception(error)
        else:
            fut.set_result(result)
    except concurrent.futures.InvalidStateError:
        pass  # 等的那边已经超时走了


class Memory(Component):
    """只有核心写；慢脑经仲裁器查。"""

    name = "memory"

    def __init__(self, config: MemoryConfig | None = None) -> None:
        self.config = config or MemoryConfig()
        self._q: queue.Queue[tuple[Any, ...]] = queue.Queue(self.config.queue_size)
        self._thread: threading.Thread | None = None
        self._opened: concurrent.futures.Future[tuple[str, int]] = concurrent.futures.Future()
        self._stopped: concurrent.futures.Future[None] = concurrent.futures.Future()
        self._closing = threading.Event()
        self.where = ""           # 实际用的库：文件路径或 ":memory:"（事件循环这边，打开后才有）
        self._db = ""             # 同上，线程这边：启动时整理要用，那时事件循环还没拿到 where
        self.sent_upto = 0        # 慢脑已经收到的游标（仲裁器的 plan 送到才前进）；落盘的在 meta，取两者较大的
        self._dropped = 0
        self._dropped_logged = 0.0

    # ---- 生命周期 ----

    async def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="memory", daemon=True)
        self._thread.start()
        try:
            self.where, self.sent_upto = await asyncio.wait_for(asyncio.wrap_future(self._opened),
                                                                self.config.open_timeout_s)
        except TimeoutError:
            log.warning("记忆库 %.1f s 内没打开，先往下启动；写照样排队", self.config.open_timeout_s)

    async def stop(self) -> None:
        if self._thread is None:
            return
        self._closing.set()
        try:
            self._q.put_nowait((_STOP,))
        except queue.Full:
            pass  # 线程每秒看一次 _closing
        try:
            await asyncio.wait_for(asyncio.wrap_future(self._stopped), 3.0)
        except TimeoutError:
            log.warning("记忆 3 s 内没写完，没写完的丢了")

    # ---- 写：放进队列就返回 ----

    def record(self, kind: str, data: dict[str, Any], *, source: str, task: str | None = None,
               planner: bool = False) -> None:
        """记一条。data 里放给慢脑看、给人查的内容（不含时间，时间在这里取）。"""
        row = (time.time(), kind, source, task, int(planner), _text(data),
               json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str))
        self._put(("record", row))

    def save_task(self, task_id: str, state: str, snapshot: dict[str, Any]) -> None:
        self._put(("task", (task_id, state, time.time(),
                            json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), default=str))))

    def planner_saw(self, upto: int) -> None:
        """慢脑收到了 id 不超过 upto 的事（plan 有了回复）：落盘的游标往前挪，不往回挪。"""
        self._put(("cursor", upto))

    def _put(self, op: tuple[Any, ...]) -> None:
        try:
            self._q.put_nowait(op)
        except queue.Full:
            self._dropped += 1
            now = time.monotonic()
            if now - self._dropped_logged >= 10:
                self._dropped_logged = now
                log.warning("记忆写不过来，已经丢了 %d 条", self._dropped)

    # ---- 读：线程里查，带超时 ----

    async def query(self, *, since: float | None = None, until: float | None = None, task: str | None = None,
                    kinds: list[str] | None = None, keywords: list[str] | None = None,
                    limit: int = 20) -> tuple[list[dict[str, Any]], bool]:
        """按时间、任务、类别、关键词（都要包含）查，取最新的 limit 条按时间顺序返回；第二项是还有没有更早的。"""
        return await self._read(self._query, since=since, until=until, task=task, kinds=kinds or [],
                                keywords=keywords or [], limit=max(1, min(limit, MAX_LIMIT)))

    async def unsent(self, after: int) -> tuple[list[dict[str, Any]], int, int]:
        """慢脑会话里没有的事：游标（after 和落盘的取大）之后、planner=1 的，按时间顺序。

        返回 (事件, 新游标, 没带上的更早的件数)；最多带 max_events 件，取最新的。
        """
        return await self._read(self._unsent, after=after, limit=self.config.max_events)

    async def keep_frame(
        self, image: dict[str, Any], data: dict[str, Any], *, task: str | None = None
    ) -> dict[str, Any]:
        """把看到的画面留下来（ADR-0008 补充 2026-11-05）：拷进 frames/、记一条 seen，返回留下来的那份的引用。

        runtime 的帧目录只留最近几张，不拷过来过一会儿就没了。没有状态目录（只在内存里）就不拷，引用照旧。
        """
        return await self._read(self._keep_frame, image=image, data=data, task=task)

    async def _read(self, fn: Any, **args: Any) -> Any:
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        try:
            self._q.put_nowait(("read", (fn, args), fut))
        except queue.Full:
            raise MemoryUnavailable("记忆忙不过来") from None
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), self.config.timeout_s)
        except TimeoutError:
            raise MemoryUnavailable(f"记忆 {self.config.timeout_s:g} s 内没查完") from None
        except sqlite3.Error as e:
            raise MemoryUnavailable(f"记忆库出错：{e}") from e

    # ---- 线程 ----

    def _loop(self) -> None:
        conn = self._open()
        next_trim = time.monotonic() + TRIM_EVERY_S
        try:
            while True:
                try:
                    batch = [self._q.get(timeout=1.0)]
                except queue.Empty:
                    batch = []
                while batch and len(batch) < 256:
                    try:
                        batch.append(self._q.get_nowait())
                    except queue.Empty:
                        break
                if batch:
                    self._run(conn, batch)
                if self._closing.is_set() and self._q.empty():
                    break
                if time.monotonic() >= next_trim:
                    next_trim = time.monotonic() + TRIM_EVERY_S
                    self._safely(conn, self._trim)
        finally:
            conn.close()
            _settle(self._stopped)

    def _run(self, conn: sqlite3.Connection, batch: list[tuple[Any, ...]]) -> None:
        """一批写在一个事务里；读在批里按先后执行，看得到前面还没提交的写（同一个连接）。"""
        for op in batch:
            if op[0] is _STOP:
                continue
            if op[0] == "read":
                (fn, args), fut = op[1], op[2]
                if not fut.set_running_or_notify_cancel():
                    continue  # 等的那边已经超时走了
                try:
                    _settle(fut, fn(conn, **args))
                except Exception as e:
                    _settle(fut, error=e)
                continue
            try:
                if not conn.in_transaction:
                    conn.execute("begin")
                self._write(conn, op)
            except sqlite3.Error:
                log.exception("记忆写入出错：%s", op[0])
        if conn.in_transaction:
            try:
                conn.execute("commit")
            except sqlite3.Error:
                log.exception("记忆提交出错，这一批没写进去")
                try:
                    conn.execute("rollback")
                except sqlite3.Error:
                    pass

    @staticmethod
    def _write(conn: sqlite3.Connection, op: tuple[Any, ...]) -> None:
        kind, payload = op
        if kind == "record":
            conn.execute("insert into records(t, kind, source, task, planner, text, data) values(?, ?, ?, ?, ?, ?, ?)",
                         payload)
        elif kind == "task":
            conn.execute("insert or replace into tasks(task_id, state, t, data) values(?, ?, ?, ?)", payload)
        elif kind == "cursor":
            conn.execute(
                "insert into meta(key, value) values(?, ?) on conflict(key) do update set "
                "value = max(cast(value as integer), cast(excluded.value as integer))",
                (_CURSOR, str(payload)),
            )

    def _open(self) -> sqlite3.Connection:
        path = self.config.path
        conn = None
        if path:
            try:
                conn = self._connect(path)
            except sqlite3.OperationalError as e:  # 打不开、没权限、磁盘满
                log.error("记忆库 %s 打不开（%s），这次开机只记在内存里", path, e)
            except sqlite3.DatabaseError as e:     # 不是 SQLite 库、文件坏了
                aside = f"{path}.broken-{time.strftime('%Y%m%d-%H%M%S')}"
                log.error("记忆库 %s 坏了（%s），改名留在 %s，另开一个新的", path, e, aside)
                try:
                    for suffix in ("", "-wal", "-shm"):
                        if Path(path + suffix).exists():
                            Path(path + suffix).rename(aside + suffix)
                    conn = self._connect(path)
                except (OSError, sqlite3.Error) as e2:
                    log.error("新的记忆库也开不了（%s），这次开机只记在内存里", e2)
            except OSError as e:                    # 建不了目录
                log.error("记忆库 %s 的目录建不了（%s），这次开机只记在内存里", path, e)
        where = path if conn is not None else ":memory:"
        if conn is None:
            conn = self._connect(":memory:")
        self._db = where
        try:
            self._trim(conn)
            self._close_stale_tasks(conn)
            row = conn.execute("select value from meta where key = ?", (_CURSOR,)).fetchone()
            cursor = int(row[0]) if row else 0
        except sqlite3.Error:
            log.exception("记忆库启动时整理出错")
            cursor = 0
        _settle(self._opened, (where, cursor))
        return conn

    @staticmethod
    def _connect(where: str) -> sqlite3.Connection:
        if where != ":memory:":
            Path(where).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(where, isolation_level=None)
        try:
            conn.execute("pragma journal_mode=wal")
            conn.execute("pragma synchronous=normal")
            conn.executescript(_SCHEMA)
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def _trim(self, conn: sqlite3.Connection) -> None:
        old = time.time() - self.config.keep_days * 86400
        final = tuple(FINAL)
        conn.execute("begin")
        conn.execute("delete from records where t < ?", (old,))
        conn.execute(f"delete from tasks where t < ? and state in ({','.join('?' * len(final))})", (old, *final))
        conn.execute("commit")
        frames = self._frames_dir()
        if frames is not None and frames.is_dir():
            for f in frames.iterdir():
                try:
                    if f.is_file() and f.stat().st_mtime < old:
                        f.unlink()
                except OSError:
                    pass  # 下一次再删

    @staticmethod
    def _safely(conn: sqlite3.Connection, fn: Any) -> None:
        """线程里定时做的事（整理）：出错只记下来、回滚，线程接着跑。线程一退，之后的写都丢、读都超时。"""
        try:
            fn(conn)
        except (sqlite3.Error, OSError):
            log.exception("记忆库整理出错，下次再试")
            if conn.in_transaction:
                try:
                    conn.execute("rollback")
                except sqlite3.Error:
                    pass

    def _frames_dir(self) -> Path | None:
        return Path(self._db).parent / "frames" if self._db and self._db != ":memory:" else None

    @staticmethod
    def _close_stale_tasks(conn: sqlite3.Connection) -> None:
        """上次开机没结束的任务：结果不知道，记作 unknown，也告诉慢脑。"""
        final = tuple(FINAL)
        rows = conn.execute(f"select task_id, data from tasks where state not in ({','.join('?' * len(final))})",
                            final).fetchall()
        if not rows:
            return
        now = time.time()
        conn.execute("begin")
        for task_id, data in rows:
            snap = json.loads(data)
            snap.update(state="unknown", note="核心重启时还没结束，结果不知道")
            conn.execute("update tasks set state = 'unknown', t = ?, data = ? where task_id = ?",
                         (now, json.dumps(snap, ensure_ascii=False, separators=(",", ":")), task_id))
            rec = {"kind": "task", "task_id": task_id, "source": snap.get("source", ""), "state": "unknown",
                   "message": f"任务 {task_id} 在核心重启时还没结束，结果不知道"}
            if snap.get("utterance"):
                rec["utterance"] = snap["utterance"]
            conn.execute(
                "insert into records(t, kind, source, task, planner, text, data) values(?, 'task', ?, ?, 1, ?, ?)",
                (now, rec["source"], task_id, _text(rec), json.dumps(rec, ensure_ascii=False, separators=(",", ":"))),
            )
        conn.execute("commit")

    def _keep_frame(self, conn: sqlite3.Connection, *, image: dict[str, Any], data: dict[str, Any],
                    task: str | None) -> dict[str, Any]:
        kept = dict(image)
        frames = self._frames_dir()
        src = Path(image.get("path", "")) if image.get("kind") == "file" else None
        if frames is not None and src is not None:
            try:
                frames.mkdir(parents=True, exist_ok=True)
                dst = frames / f"{time.strftime('%Y%m%d-%H%M%S')}-{src.name}"
                tmp = dst.with_name(dst.name + ".tmp")
                shutil.copyfile(src, tmp)
                tmp.replace(dst)
                kept = {"kind": "file", "path": str(dst)}
            except OSError as e:
                log.warning("画面 %s 没留下来（%s），记的是 runtime 的临时文件", src, e)
        rec = {"kind": "seen", **data, "image": kept, **({"task_id": task} if task else {})}
        conn.execute("insert into records(t, kind, source, task, planner, text, data) values(?, 'seen', ?, ?, 0, ?, ?)",
                     (time.time(), data.get("source", "camera"), task, _text(rec),
                      json.dumps(rec, ensure_ascii=False, separators=(",", ":"))))
        return kept

    # ---- 线程里的查询 ----

    @staticmethod
    def _query(conn: sqlite3.Connection, *, since: float | None, until: float | None, task: str | None,
               kinds: list[str], keywords: list[str], limit: int) -> tuple[list[dict[str, Any]], bool]:
        conds: list[tuple[str, Any]] = []    # (条件, 参数)
        if since is not None:
            conds.append(("t >= ?", since))
        if until is not None:
            conds.append(("t <= ?", until))
        if task:
            conds.append(("task = ?", task))
        for word in keywords:
            escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conds.append(("text like ? escape '\\'", f"%{escaped}%"))
        where = [c for c, _ in conds]
        args: list[Any] = [a for _, a in conds]
        if kinds:
            where.append(f"kind in ({','.join('?' * len(kinds))})")
            args += kinds
        sql = "select t, data from records" + (" where " + " and ".join(where) if where else "")
        rows = conn.execute(sql + " order by id desc limit ?", (*args, limit + 1)).fetchall()
        more = len(rows) > limit
        return [{"time": iso(t), **json.loads(data)} for t, data in reversed(rows[:limit])], more

    @staticmethod
    def _unsent(conn: sqlite3.Connection, *, after: int, limit: int) -> tuple[list[dict[str, Any]], int, int]:
        row = conn.execute("select value from meta where key = ?", (_CURSOR,)).fetchone()
        start = max(after, int(row[0]) if row else 0)
        rows = conn.execute("select id, t, data from records where id > ? and planner = 1 order by id desc limit ?",
                            (start, limit + 1)).fetchall()
        if not rows:
            return [], start, 0
        skipped = 0
        if len(rows) > limit:
            skipped = conn.execute("select count(*) from records where id > ? and id < ? and planner = 1",
                                   (start, rows[limit - 1][0])).fetchone()[0]
        upto = rows[0][0]
        return [{"time": iso(t), **json.loads(data)} for _, t, data in reversed(rows[:limit])], upto, skipped
