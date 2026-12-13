import os, json, sqlite3, asyncio, hashlib, hmac, time, statistics, io, zipfile
from urllib.parse import parse_qsl
from pathlib import Path
import httpx, uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, WebAppInfo
load_dotenv()
TOKEN=os.environ['BOT_TOKEN']; REGION=os.getenv('REGION','RU'); WEB=os.getenv('WEB_URL','')
ROOT=Path(__file__).parent
app=FastAPI(); dp=Dispatcher(); catalog={}; cache={}; lock=asyncio.Lock()
db=sqlite3.connect(ROOT/'presets.db'); db.execute('CREATE TABLE IF NOT EXISTS presets(id INTEGER PRIMARY KEY, uid INTEGER, name TEXT, item TEXT, materials TEXT)'); db.commit()
class Material(BaseModel):
    item: str
    qty: int=Field(ge=1,le=1000000)
class Preset(BaseModel):
    name: str=Field(min_length=1,max_length=100)
    item: str
    materials: list[Material]=Field(default_factory=list,max_length=30)
async def load_catalog():
    p=ROOT/'catalog.json'
    if p.exists(): catalog.update(json.loads(p.read_text(encoding='utf8'))); return
    async with httpx.AsyncClient(timeout=180,follow_redirects=True) as c:
        r=await c.get('https://codeload.github.com/EXBO-Studio/stalzone-database/zip/refs/heads/main'); r.raise_for_status()
    realm='ru' if REGION=='RU' else 'global'
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        for n in z.namelist():
            if f'/{realm}/items/' not in n or not n.endswith('.json'): continue
            try:
                d=json.loads(z.read(n)); name=d.get('name',{}); tr=name.get('lines',{}) if isinstance(name,dict) else {}; label=tr.get('ru') or tr.get('en') or (name if isinstance(name,str) else Path(n).stem)
                catalog[Path(n).stem]=label
            except (ValueError,AttributeError): continue
    if not catalog: raise RuntimeError('Каталог пуст')
    p.write_text(json.dumps(catalog,ensure_ascii=False),encoding='utf8')
def search(q): return [{'id':k,'name':v} for k,v in catalog.items() if q.casefold() in str(v).casefold() or q==k][:30]
async def price(item):
    async with lock:
        if item in cache and time.monotonic()-cache[item][0]<120: return cache[item][1]
        async with httpx.AsyncClient(timeout=20) as c:
            r=await c.get(f'https://eapi.stalzone.com/{REGION}/auction/{item}/history',params={'limit':50},headers={'Client-Id':os.environ['CLIENT_ID'],'Client-Secret':os.environ['CLIENT_SECRET']}); r.raise_for_status()
        values=[x['price']/x['amount'] for x in r.json()['prices'] if x['amount']>0]; result=round(statistics.median(values),2) if values else None
        cache[item]=(time.monotonic(),result); return result
async def safe_price(item):
    try: return await price(item)
    except (httpx.HTTPError,ValueError,KeyError): return None
def save(uid,p):
    if p.item not in catalog or any(m.item not in catalog for m in p.materials): raise ValueError('Неизвестный предмет')
    db.execute('INSERT INTO presets(uid,name,item,materials) VALUES(?,?,?,?)',(uid,p.name,p.item,json.dumps([m.model_dump() for m in p.materials]))); db.commit()
async def listing(uid):
    out=[]
    for i,n,item,raw in db.execute('SELECT id,name,item,materials FROM presets WHERE uid=?',(uid,)).fetchall():
        sell=await safe_price(item); ms=json.loads(raw); total=0; missing=False
        for m in ms:
            v=await safe_price(m['item']); m.update(name=catalog.get(m['item'],m['item']),price=v); missing|=v is None; total+=(v or 0)*m['qty']
        cost=total if ms and not missing else None
        out.append(dict(id=i,name=n,item=catalog.get(item,item),price=sell,materials=ms,cost=cost,profit=sell-cost if sell is not None and cost is not None else None))
    return out
def delete(uid,i): db.execute('DELETE FROM presets WHERE uid=? AND id=?',(uid,i)); db.commit()
def auth(raw):
    try:
        d=dict(parse_qsl(raw,strict_parsing=True)); signature=d.pop('hash'); msg='\n'.join(f'{k}={v}' for k,v in sorted(d.items())); key=hmac.new(b'WebAppData',TOKEN.encode(),hashlib.sha256).digest(); expected=hmac.new(key,msg.encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature,expected) or not 0<=time.time()-int(d['auth_date'])<=86400: raise ValueError()
        return int(json.loads(d['user'])['id'])
    except Exception: raise HTTPException(401,'Откройте приложение через Telegram')
@app.get('/')
async def home(): return FileResponse(ROOT/'index.html')
@app.get('/api/search')
async def api_search(q:str,x_init_data:str=Header('')): auth(x_init_data); return search(q)
@app.get('/api/presets')
async def api_list(x_init_data:str=Header('')): return await listing(auth(x_init_data))
@app.post('/api/presets')
async def api_save(p:Preset,x_init_data:str=Header('')):
    try: save(auth(x_init_data),p)
    except ValueError as e: raise HTTPException(400,str(e))
    return {'ok':True}
@app.delete('/api/presets/{i}')
async def api_delete(i:int,x_init_data:str=Header('')): delete(auth(x_init_data),i); return {'ok':True}
@dp.message(CommandStart())
async def start(m:Message):
    keys=[[KeyboardButton(text='Пресеты'),KeyboardButton(text='Создать пресет')]]
    if WEB.startswith('https://'): keys.append([KeyboardButton(text='Открыть Mini App',web_app=WebAppInfo(url=WEB))])
    await m.answer('CraftTools ZL • '+REGION+'\nВыберите действие. /search название — поиск предметов.',reply_markup=ReplyKeyboardMarkup(keyboard=keys,resize_keyboard=True))
@dp.message(Command('search'))
async def find(m:Message):
    q=m.text.partition(' ')[2]; await m.answer('\n'.join(f"{x['name']} — {x['id']}" for x in search(q))[:3900] or 'Нет результатов')
@dp.message(F.text=='Создать пресет')
async def help_create(m:Message): await m.answer('Найдите ID через /search название. Затем /save Название | ID готового предмета | ID:количество, ID:количество. Последняя часть необязательна.')
@dp.message(Command('save'))
async def add(m:Message):
    try:
        parts=[x.strip() for x in m.text.partition(' ')[2].split('|')]; materials=[]
        if len(parts)>2 and parts[2]:
            for s in parts[2].split(','):
                item,qty=s.strip().split(':'); materials.append(Material(item=item.strip(),qty=int(qty)))
        save(m.from_user.id,Preset(name=parts[0],item=parts[1],materials=materials)); await m.answer('Пресет сохранён')
    except (ValueError,IndexError): await m.answer('Проверьте формат и ID предметов.')
@dp.message(F.text=='Пресеты')
async def show(m:Message):
    await m.answer('Получаю цены…'); rows=await listing(m.from_user.id)
    if not rows: await m.answer('Нет пресетов.'); return
    for p in rows:
        await m.answer(f"{p['name']} • #{p['id']}\nЦена: {p['price']}\nКрафт: {p['cost']}\nРазница: {p['profit']}\nNone — нет данных или материалов.\n/delete {p['id']}")
@dp.message(Command('delete'))
async def remove(m:Message):
    try: delete(m.from_user.id,int(m.text.partition(' ')[2])); await m.answer('Готово')
    except ValueError: await m.answer('Укажите номер пресета')
async def main():
    await load_catalog(); bot=Bot(TOKEN); server=uvicorn.Server(uvicorn.Config(app,host='0.0.0.0',port=int(os.getenv('PORT','8000')))); await asyncio.gather(server.serve(),dp.start_polling(bot))
if __name__=='__main__': asyncio.run(main())
