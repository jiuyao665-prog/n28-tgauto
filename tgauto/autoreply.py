import asyncio
import os
import time
from telethon import TelegramClient, events

API_ID = int(os.environ.get('TG_API_ID') or 0)
API_HASH = (os.environ.get('TG_API_HASH') or '').strip()
if not API_ID or not API_HASH:
    raise RuntimeError('请先配置环境变量 TG_API_ID 和 TG_API_HASH')
SESSION = 'my_tg'

# 规则：关键词 -> 回复内容
RULES = [
    ('恭喜在', 'dd123456'),
]
# 群白名单：留空 = 所有群生效；填群号（如 -1003858203119）只在这些群生效
WHITE_LIST = []
COOLDOWN = 20

client = TelegramClient(SESSION, API_ID, API_HASH)
last_reply = {}

def in_scope(chat_id):
    if not WHITE_LIST:
        return True
    return chat_id in WHITE_LIST

@client.on(events.NewMessage(incoming=True))
async def handler(event):
    try:
        if not event.is_group:
            return
        chat_id = event.chat_id
        text = event.raw_text or ''
        if not text or not in_scope(chat_id):
            return
        for kw, reply in RULES:
            if kw in text:
                now = time.time()
                key = (chat_id, kw)
                if now - last_reply.get(key, 0) < COOLDOWN:
                    return
                last_reply[key] = now
                await event.reply(reply)
                print('MSGREPLY|%s|%s|%s' % (chat_id, kw, reply), flush=True)
                break
    except Exception as e:
        print('ERR', repr(e), flush=True)

async def main():
    await client.start()
    me = await client.get_me()
    print('RUNNING as', me.id, me.first_name, '| groups:', 'ALL' if not WHITE_LIST else WHITE_LIST, flush=True)
    await client.run_until_disconnected()

try:
    client.loop.run_until_complete(main())
except KeyboardInterrupt:
    pass
