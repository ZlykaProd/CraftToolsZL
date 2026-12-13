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
from fractions import Fraction
from collections import Counter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
class Create(StatesGroup):
    name=State()
    item=State()
    materials=State()
def resolve(name):
    name=name.strip()
    if name in catalog: return name
    matches=[k for k,v in catalog.items() if str(v).casefold()==name.casefold()]
    if len(matches)!=1: raise ValueError('Не найдено однозначное название: '+name+'. Используйте /search и ID.')
    return matches[0]
def parse_materials(raw):
    counts=Counter()
    for part in raw.split(','):
        name,sep,qty=part.strip().partition('*')
        counts[resolve(name)]+=int(qty) if sep else 1
    return [Material(item=k,qty=v) for k,v in counts.items()]
async def price(item):
    async with lock:
        if item in cache and time.monotonic()-cache[item][0]<15: return cache[item][1]
        levels=Counter(); offset=0; complete=True; seen=set()
        async with httpx.AsyncClient(timeout=20) as c:
            while True:
                r=await c.get(f'https://eapi.stalzone.com/{REGION}/auction/{item}/lots',params={'limit':200,'offset':offset,'sort':'buyout_price','order':'asc'},headers={'Client-Id':os.environ['CLIENT_ID'],'Client-Secret':os.environ['CLIENT_SECRET']})
                r.raise_for_status(); data=r.json(); lots=data['lots']
                fingerprint=json.dumps(lots,sort_keys=True)
                if fingerprint in seen: complete=False; break
                seen.add(fingerprint)
                for lot in lots:
                    n=lot['amount']; p=lot.get('buyoutPrice')
                    if n>0 and p and p>0: levels[Fraction(p,n)]+=n
                offset+=len(lots)
                if offset>=data['total']: break
                if not lots or offset>=2000: complete=False; break
                await asyncio.sleep(.3)
        rows=[dict(price=float(p),amount=n) for p,n in sorted(levels.items())]
        result=dict(price=rows[0]['price'] if rows else None,amount=rows[0]['amount'] if rows else 0,levels=rows,complete=complete,updated=int(time.time()))
        cache[item]=(time.monotonic(),result); return result
async def safe_price(item):
    try: return await price(item)
    except (httpx.HTTPError,ValueError,KeyError,TypeError): return dict(price=None,amount=None,levels=[],complete=False,error=True)
def estimate(q,qty):
    if not q['complete']: return None
    total=0
    for level in q['levels']:
        n=min(qty,level['amount']); total+=n*level['price']; qty-=n
        if not qty: return round(total,2)
    return None
def save(uid,p):
    if p.item not in catalog or any(m.item not in catalog for m in p.materials): raise ValueError('Неизвестный предмет')
    db.execute('INSERT INTO presets(uid,name,item,materials) VALUES(?,?,?,?)',(uid,p.name,p.item,json.dumps([m.model_dump() for m in p.materials]))); db.commit()
async def listing(uid):
    out=[]
    for i,n,item,raw in db.execute('SELECT id,name,item,materials FROM presets WHERE uid=?',(uid,)).fetchall():
        quote=await safe_price(item); sell=quote['price']; ms=json.loads(raw); total=0; missing=False
        for m in ms:
            q=await safe_price(m['item']); cost=estimate(q,m['qty']); m.update(name=catalog.get(m['item'],m['item']),price=q['price'],amount=q['amount'],quote=q,cost=cost); missing|=cost is None; total+=cost or 0
        cost=round(total,2) if ms and not missing else None
        out.append(dict(id=i,name=n,item=catalog.get(item,item),price=sell,quote=quote,materials=ms,cost=cost,profit=round(sell-cost,2) if sell is not None and cost is not None else None))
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
class NamedPreset(BaseModel):
    name: str
    item: str
    materials: str=''
@app.post('/api/named-presets')
async def named_save(p:NamedPreset,x_init_data:str=Header('')):
    uid=auth(x_init_data)
    try: save(uid,Preset(name=p.name,item=resolve(p.item),materials=parse_materials(p.materials) if p.materials.strip() else []))
    except ValueError as e: raise HTTPException(400,str(e))
    return {'ok':True}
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
async def start(m:Message,state:FSMContext):
    await state.clear()
    keys=[[KeyboardButton(text='Пресеты'),KeyboardButton(text='Создать пресет')]]
    if WEB.startswith('https://'): keys.append([KeyboardButton(text='Открыть Mini App',web_app=WebAppInfo(url=WEB))])
    await m.answer('CraftTools ZL • '+REGION+'\nВыберите действие. /search название — поиск предметов.',reply_markup=ReplyKeyboardMarkup(keyboard=keys,resize_keyboard=True))
@dp.message(Command('search'))
async def find(m:Message):
    q=m.text.partition(' ')[2]; await m.answer('\n'.join(f"{x['name']} — {x['id']}" for x in search(q))[:3900] or 'Нет результатов')
@dp.message(F.text=='Создать пресет')
async def help_create(m:Message,state:FSMContext):
    await state.clear()
    await m.answer('Выберите тип пресета',reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text='Сохранить предмет')],[KeyboardButton(text='Сохранить крафт предмета')],[KeyboardButton(text='Назад')]],resize_keyboard=True))
@dp.message(F.text=='Назад')
async def back(m:Message,state:FSMContext): await start(m,state)
@dp.message(F.text.in_({'Сохранить предмет','Сохранить крафт предмета'}))
async def begin(m:Message,state:FSMContext):
    await state.clear(); await state.update_data(craft=m.text=='Сохранить крафт предмета'); await state.set_state(Create.name); await m.answer('Введите название пресета')
@dp.message(Create.name,F.text)
async def set_name(m:Message,state:FSMContext):
    if not 1<=len(m.text.strip())<=100: await m.answer('Название от 1 до 100 символов'); return
    await state.update_data(name=m.text.strip()); await state.set_state(Create.item); await m.answer('Введите точное название готового предмета')
@dp.message(Create.item,F.text)
async def set_item(m:Message,state:FSMContext):
    try: item=resolve(m.text)
    except ValueError as e: await m.answer(str(e)); return
    d=await state.get_data()
    if d['craft']:
        await state.update_data(item=item); await state.set_state(Create.materials); await m.answer('Введите материалы через запятую. Например: Железо*5, Медь*2. Без * количество равно 1.')
    else:
        save(m.from_user.id,Preset(name=d['name'],item=item)); await start(m,state); await m.answer('Предмет сохранён')
@dp.message(Create.materials,F.text)
async def set_materials(m:Message,state:FSMContext):
    try:
        d=await state.get_data(); save(m.from_user.id,Preset(name=d['name'],item=d['item'],materials=parse_materials(m.text)))
    except ValueError as e: await m.answer(str(e)); return
    await start(m,state); await m.answer('Крафт сохранён')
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
        lines=[f"{p['name']} • #{p['id']}",p['item'],quote_text(p['quote'])]
        for mat in p['materials']: lines.append(f"{mat['name']} × {mat['qty']} — {quote_text(mat['quote'])}")
        if p['materials']: lines.append(f"Крафт: {p['cost'] if p['cost'] is not None else 'нет данных'}")
        lines.append(f"/delete {p['id']}")
        for line in lines: await m.answer(line[:4000])
def quote_text(q):
    if q.get('error'): return 'Ошибка API'
    if not q['levels']: return 'Нет лотов с выкупом'
    return ('; '.join(f"{x['price']:,.2f} ₽/шт — {x['amount']} шт." for x in q['levels'][:5]))+(' (неполная выборка)' if not q['complete'] else '')
@dp.message(Command('delete'))
async def remove(m:Message):
    try: delete(m.from_user.id,int(m.text.partition(' ')[2])); await m.answer('Готово')
    except ValueError: await m.answer('Укажите номер пресета')
async def main():
    await load_catalog(); bot=Bot(TOKEN); server=uvicorn.Server(uvicorn.Config(app,host='0.0.0.0',port=int(os.getenv('PORT','8000')))); await asyncio.gather(server.serve(),dp.start_polling(bot))
if __name__=='__main__': asyncio.run(main())
