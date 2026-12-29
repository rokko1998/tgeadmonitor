"""Main process."""
from __future__ import annotations
import asyncio
import logging
import signal
import sys
import time
from telethon.errors import FloodWaitError, RPCError
from src.config.loader import ConfigError, load_config
from src.metrics import Metrics
from src.maintenance import Maintenance
from src.processing.pipeline import Pipeline
from src.processing.semantic_worker import SemanticWorker
from src.settings import Settings, SettingsError
from src.storage.database import Database
from src.storage.database import _utc
from src.telegram.chat_manager import ChatManager
from src.telegram.listener import Listener, build_client
from src.telegram.notifier import Notifier

log = logging.getLogger("main")

async def metrics_loop(metrics: Metrics, interval: int = 3600) -> None:
    while True:
        await asyncio.sleep(interval)
        metrics.log_summary()

async def resolve_sources(listener: Listener, db: Database, dialogs=()) -> list:
    # Local membership from get_dialogs remains usable while Telegram limits lookups.
    available = listener.resolve_dialogs(dialogs)
    previous = float(db.runtime_value("source_resolve_after") or 0)
    listener.retry_after = max(listener.retry_after, previous)
    available.extend(await listener.resolve_chats())
    if listener.retry_after > max(time.time(), previous):
        db.set_runtime_value("source_resolve_after", str(listener.retry_after))
    return available

async def restore_sources(listener: Listener, pipeline: Pipeline, db: Database) -> None:
    """Retry unavailable sources after temporary startup errors, without joining them."""
    while True:
        await asyncio.sleep(60)
        if max(listener.retry_after, db.source_cooldown_until()) > time.time():
            continue
        dialogs = ()
        if any(c.chat_id not in listener.resolved and not c.username for c in listener.chats):
            try:
                dialogs = await listener.client.get_dialogs()
            except FloodWaitError as exc:
                listener.retry_after = time.time() + exc.seconds + 1
                continue
            except (RPCError, OSError):
                continue
        for chat in await resolve_sources(listener, db, dialogs):
            pipeline.register_chat(chat)
            db.upsert_source(chat)

async def run() -> None:
    try:
        settings = Settings.from_env()
    except SettingsError as e:
        print(f"Settings error: {e}", file=sys.stderr)
        sys.exit(2)

    logging.basicConfig(level=settings.log_level,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("telethon").setLevel(logging.WARNING)

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(settings.db_path)
    try:
        cfg = load_config(settings.config_dir)
    except ConfigError as e:
        log.error("Config error: %s", e)
        sys.exit(2)

    db.seed_sources_once()
    cfg.chats = db.runtime_sources()
    if not db.runtime_value("semantic_started_at_v1"):
        with db.conn:
            # Historical pending regex notifications must not bypass the new gate.
            db.conn.execute("UPDATE notifications SET status='superseded' WHERE status='pending'")
            db.conn.execute("INSERT INTO runtime_state VALUES('semantic_started_at_v1',?)", (_utc(),))

    metrics = Metrics()
    notifier = Notifier(settings.bot_token, settings.owner_chat_id, db, metrics,
                        monthly_budget_usd=settings.jev_monthly_budget_usd)
    await notifier.start()
    pipeline = Pipeline(cfg, db, notifier, metrics, store_all=settings.store_all_messages)
    semantic = SemanticWorker(db,settings,notifier,metrics)
    maintenance = Maintenance(db,settings,notifier)

    client = build_client(settings.api_id, settings.api_hash, settings.session, settings.data_dir)
    await client.connect()
    if not await client.is_user_authorized():
        log.error("Telegram account is not authorized.")
        sys.exit(2)

    # StringSession does not retain the entity cache between container rebuilds.
    # Loading dialogs restores access hashes needed to resolve private chat IDs.
    startup_retry_after = db.source_cooldown_until()
    dialogs = ()
    if startup_retry_after <= time.time():
        try:
            dialogs = await client.get_dialogs()
        except FloodWaitError as exc:
            startup_retry_after = time.time() + exc.seconds + 1
            log.warning("Dialog preload limited for %s seconds", exc.seconds)
        except RPCError as exc:
            log.warning("Could not preload dialogs: %s", type(exc).__name__)

    listener = Listener(client, cfg.enabled_chats(), pipeline.handle)
    listener.retry_after = startup_retry_after
    available = await resolve_sources(listener, db, dialogs)
    if not available:
        log.warning("No available chats yet. Add sources by sending links to the bot.")

    for chat in available:
        pipeline.register_chat(chat)
    db.upsert_sources(available)
    listener.register()

    manager = ChatManager(client, db, listener, pipeline, cfg.source_types)
    notifier.set_chat_manager(manager)
    for chat in cfg.enabled_chats():
        if db.should_auto_join(chat):
            manager.submit(f"@{chat.username}", notify=False)

    log.info("Monitoring %d chats. Commands: /help /chats /jev /indirect /addchat", len(available))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    tasks = [
        asyncio.create_task(notifier.run_sender(), name="sender"),
        asyncio.create_task(notifier.run_polling(), name="polling"),
        asyncio.create_task(manager.run(notifier.send_owner), name="source_onboarding"),
        asyncio.create_task(restore_sources(listener, pipeline, db), name="source_restore"),
        asyncio.create_task(metrics_loop(metrics), name="metrics"),
        asyncio.create_task(semantic.run(), name="semantic"),
        asyncio.create_task(maintenance.run(), name="maintenance"),
        asyncio.create_task(client.run_until_disconnected(), name="telethon"),
        asyncio.create_task(stop.wait(), name="stop"),
    ]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in done:
        if not task.cancelled() and task.exception():
            log.error("Task %s failed: %s", task.get_name(), task.exception())
    for t in pending:
        t.cancel()
    await asyncio.gather(*pending, return_exceptions=True)

    await client.disconnect()
    await notifier.close()
    db.close()

def main() -> None:
    while True:
        try:
            asyncio.run(run())
            return
        except SystemExit:
            raise
        except Exception:
            log.exception("Fatal error, restarting in 15s")
            import time
            time.sleep(15)

if __name__ == "__main__":
    main()
