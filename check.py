import asyncio, aiosqlite

async def main():
    async with aiosqlite.connect("gifts_monitor.db") as db:
        async with db.execute("SELECT key, value FROM bot_settings WHERE key LIKE 'trial_until_%'") as cur:
            rows = await cur.fetchall()
            print(rows if rows else "(ПУСТО)")

asyncio.run(main())